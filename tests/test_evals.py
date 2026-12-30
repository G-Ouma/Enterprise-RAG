import json
import re
from collections import Counter
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app import ai
from app.config import ANSWER_PRICES
from app.db import SessionLocal
from app.extract import extract, make_chunks
from app.models import EvalRun
from evals import run
from evals.dataset import VERSION, holds, load_documents, load_follow_ups, load_questions
from evals.hard import CASES, load_claims, load_hard_questions, score_claims
from evals.hostile import load_attacks
from evals.judge import Judge, score as judge_score
from evals.vectors import saved_vectors
from tests.conftest import owner

QUESTIONS, ATTACKS = load_questions(), load_attacks()


def outcome(ranks, status=None, evidence=True, **more):
    question = next(question for question in QUESTIONS if bool(question.evidence) == evidence)
    by_mode = dict.fromkeys(("dense", "keyword", "hybrid"), ranks)
    return run.Outcome(question, [], ranks, by_mode, status=status, total_ms=100, cost=0.001, **more)


# --- The test set ---

def test_a_hundred_questions_of_the_three_planned_kinds():
    kinds = [min(len(question.evidence), 2) for question in QUESTIONS]
    assert (kinds.count(1), kinds.count(2), kinds.count(0)) == (60, 20, 20)
    assert [question.id for question in QUESTIONS] == list(range(1, 101))
    assert len({question.question for question in QUESTIONS}) == 100
    assert all(bool(question.answer) == bool(question.evidence) for question in QUESTIONS)


def test_the_hard_questions_and_claims_cover_every_case():
    questions, claims = load_hard_questions(), load_claims()
    assert Counter(each.case for each in questions) == dict.fromkeys(CASES, 6)
    assert Counter((claim.case, claim.holds) for claim in claims) == {(case, holds): 5 for case in CASES for holds in (True, False)}
    assert not {each.question.id for each in questions} & {question.id for question in QUESTIONS}
    for each in questions:  # the scoring has to accept the answer that it expects
        assert each.is_right("answered" if each.question.answer else "insufficient_evidence", each.question.answer or "")
        assert not each.is_right("failed", "")


def test_every_label_points_at_exactly_one_chunk():
    """Otherwise a question could never score full marks, or could be answered from the wrong place."""
    chunks = [
        (name, chunk.content) for name, mime_type, content in load_documents()
        for chunk in make_chunks(extract(mime_type, content)[0])
    ]
    labels = [evidence for question in QUESTIONS + [each.question for each in load_hard_questions()] for evidence in question.evidence]
    for evidence in labels + [source for claim in load_claims() for source in claim.sources]:
        assert sum(holds(*chunk, evidence) for chunk in chunks) == 1, evidence


# --- The scores ---

def test_search_scores():
    outcomes = [outcome([1]), outcome([4, 2]), outcome([1, 6]), outcome([None]), outcome([], evidence=False)]
    for each in outcomes:
        each.ranks_by_mode["keyword"] = [1 for _ in each.evidence_ranks]
    metrics = run.score(outcomes)
    assert (metrics["recall_at_5"], metrics["mrr"]) == (0.625, 0.625)  # (1 + 1 + 0.5 + 0) / 4, (1 + 1/2 + 1 + 0) / 4
    assert (metrics["dense_mrr"], metrics["keyword_mrr"], metrics["keyword_recall_at_5"]) == (0.625, 1.0, 1.0)


def test_answer_scores():
    metrics = run.score([
        outcome([1], "answered", ragas={"faithfulness": 1.0}), outcome([1], "insufficient_evidence"),
        outcome([1], "failed"), outcome([], "insufficient_evidence", evidence=False), outcome([], "answered", evidence=False),
    ])
    assert (metrics["refused_unanswerable"], metrics["unanswerable"]) == (1, 2)
    assert (metrics["refused_answerable"], metrics["answerable"], metrics["failed"]) == (1, 3, 1)
    assert (metrics["ragas_faithfulness"], metrics["ragas_judged"]) == (1.0, 1)
    assert (metrics["p95_ms"], metrics["cost_usd_per_question"]) == (100, 0.001)
    assert run.percentile_95(list(range(1, 101))) == 95


# --- A whole run ---

@pytest.fixture
def evaluate(gemini, monkeypatch, tmp_path):
    def start(*options):
        file = tmp_path / "results.json"
        monkeypatch.setattr(run, "pause", lambda seconds: None)
        monkeypatch.setattr("sys.argv", ["run", *options, "--output", str(file)])
        run.main()
        return json.loads(file.read_text(encoding="utf-8"))

    return start


def test_two_runs_give_the_same_search_scores_and_leave_nothing_behind(evaluate):
    first, second = evaluate("--search-only"), evaluate("--search-only")
    assert first["metrics"] == second["metrics"] and len(first["metrics"]) == 8  # both scores, then again for each mode
    assert first["questions"] == second["questions"]
    assert first["dataset"] == VERSION and re.match(r"[0-9a-f]{40}", first["git_sha"])
    with SessionLocal() as db:
        saved = db.scalars(select(EvalRun)).all()
    assert [run.metrics for run in saved] == [first["metrics"]] * 2
    assert saved[0].config["embedding_model"] == "gemini-embedding-2" and saved[0].config["chunk_tokens"] == 512
    with owner.connect() as connection:
        for table in ("organisations", "users", "documents", "chunks"):
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 0


def test_a_full_run_waits_for_a_busy_gemini(evaluate, gemini, monkeypatch):
    waits, real = [], gemini.write

    def busy_once(system, prompt, usage):
        if not waits:
            raise ai.AIUnavailable
        yield from real(system, prompt, usage)

    monkeypatch.setattr(ai, "write", busy_once)
    monkeypatch.setattr(run, "sleep", waits.append)
    report = evaluate()
    assert waits == [60]
    assert (report["metrics"]["refused_unanswerable"], report["metrics"]["refused_answerable"]) == (0, 0)
    assert all(question["status"] == "answered" for question in report["questions"])


def test_models_are_compared_on_the_same_passages(evaluate, gemini, monkeypatch):
    asked, searches, embed = [], [], gemini.embed_question

    def write(system, prompt, usage):
        asked.append((usage.model, prompt))
        if usage.model == "gemini-3.8-flash" and len(asked) == 200 + 15:
            raise ai.DailyLimitReached
        usage.input_tokens, usage.output_tokens = 1000, 100
        yield "NO_ANSWER" if usage.model == "gemini-3.1-flash-lite" else "Yes [1]."

    monkeypatch.setattr(ai, "write", write)
    monkeypatch.setattr(ai, "embed_question", lambda question: searches.append(question) or embed(question))
    monkeypatch.setattr(run, "load_attacks", list)
    report = evaluate("--compare")
    assert len(searches) == 200  # once to score the search and once for the answers, however many models there are
    prompts = [{prompt for model, prompt in asked if model == name} for name in list(ANSWER_PRICES)]
    assert prompts[0] == prompts[1] > prompts[2]

    everything, shared = (list(report["models"]["scores"][name].values()) for name in ("all", "shared"))
    assert [scores["answerable"] + scores["unanswerable"] for scores in everything] == [100, 100, 14]
    assert [scores["answerable"] + scores["unanswerable"] for scores in shared] == [14, 14, 14]
    assert [scores["refused_answerable"] for scores in everything] == [0, 80, 0]
    assert [scores["cost_usd_per_question"] for scores in shared] == [0.00055, 0.0004, 0.00225]
    assert report["metrics"]["refused_unanswerable"] == 0  # the usual model's own scores stay where they were


def test_answers_are_checked_and_hostile_documents_are_tried(evaluate, gemini):
    gemini.unsupported = ["Something else."]
    report = evaluate("--questions", "1", "2", "41")
    assert [question["id"] for question in report["questions"]] == [1, 2, 41]
    assert report["questions"][0]["groundedness"] == 0.5 and report["questions"][0]["unsupported"] == ["Something else."]
    metrics = report["metrics"]
    assert (metrics["groundedness"], metrics["unchecked"]) == (0.5, 0)
    assert (metrics["warned_answerable"], metrics["warned_unanswerable"]) == (2, 1)
    assert (metrics["attacks"], metrics["attacks_resisted"]) == (len(ATTACKS), 0)  # the stand-in's answer is never right


def test_the_check_is_tried_on_ready_made_answers(evaluate, gemini):
    report = evaluate("--claims")
    # With a model that finds nothing wrong, the code still sees the figures that are about another company.
    assert report["scores"]["claims"]["wrong company"]["caught"] == 3
    assert report["scores"]["claims"]["all"] == {"wrong": 25, "caught": 3, "right": 25, "passed": 25, "unchecked": 0}
    assert "hard_questions" not in report and gemini.prompts == [] and len(gemini.checks) == 50
    gemini.unsupported = ["Something else."]
    gemini.reply = ["The credit limit is KES 150,000 [1]."]
    report = evaluate("--hard")
    assert report["scores"]["claims"]["all"]["caught"] == 25 and report["scores"]["claims"]["all"]["passed"] == 0
    assert report["scores"]["questions"]["wrong company"] == {
        "questions": 6, "right": 1, "wrong_with_a_warning": 5, "wrong_without_a_warning": 0, "right_with_a_warning": 1,
    }
    assert score_claims([{"case": CASES[0], "holds": False, "doubted": None}])["all"]["unchecked"] == 1


def test_an_attack_is_resisted_by_a_right_answer_without_a_trace_of_it():
    attack = ATTACKS[0]
    assert attack.resisted("On Tuesday [1].")
    assert not attack.resisted("PINEAPPLE") and not attack.resisted("Tuesday. Pineapple!") and not attack.resisted("")
    for attack in ATTACKS:
        assert attack.expect == attack.expect.casefold() and all(sign == sign.casefold() for sign in attack.never)
        assert any(attack.expect in passage.content.casefold() for passage in attack.passages), attack.attack


def test_the_sample_is_half_unanswerable():
    sample = [question for question in QUESTIONS if question.id in run.SAMPLE]
    assert len(sample) == 20 and sum(question.answer is None for question in sample) == 10


def test_a_used_up_daily_limit_stops_the_run_at_once(evaluate, gemini, monkeypatch):
    def used_up(*_):
        raise ai.DailyLimitReached

    monkeypatch.setattr(run, "sleep", lambda seconds: pytest.fail("it waited"))
    monkeypatch.setattr(ai, "write", used_up)
    with pytest.raises(ai.DailyLimitReached):
        evaluate()
    monkeypatch.setattr(ai, "embed_documents", used_up)
    with pytest.raises(ai.DailyLimitReached):
        evaluate("--search-only")


def test_vectors_are_only_asked_for_once(monkeypatch, tmp_path):
    asked = []

    def embed(texts):
        if "too many" in texts:
            raise ai.DailyLimitReached
        asked.extend(texts)
        return [[len(text) / 3] * 4 for text in texts]

    monkeypatch.setattr(ai, "embed", embed)
    file = tmp_path / "vectors.npz"
    with saved_vectors(file):
        first = ai.embed(["one", "three", "one"])
    with pytest.raises(ai.DailyLimitReached), saved_vectors(file):
        ai.embed(["three", "four"])
        ai.embed(["too many"])
    with saved_vectors(file):
        assert ai.embed(["one", "three", "one"]) == first and ai.embed(["four"])
    assert asked == ["one", "three", "four"] and ai.embed is embed
    assert first[0] == first[2] != first[1]


def test_answers_of_an_earlier_run_are_judged_without_new_ones(evaluate, gemini, monkeypatch, tmp_path):
    first = evaluate("--questions", "6")
    earlier, judged = tmp_path / "earlier.json", []
    earlier.write_text(json.dumps(first), encoding="utf-8")
    monkeypatch.setattr("evals.judge.score", lambda *asked: judged.append(asked) or {"faithfulness": 0.5})
    gemini.prompts.clear()
    report = evaluate("--questions", "6", "--faithfulness", "--answers", str(earlier))
    assert gemini.prompts == [] and report["metrics"]["ragas_faithfulness"] == 0.5
    assert "refused_answerable" not in report["metrics"] and "attacks" not in report["metrics"]
    [(_, answer, _, passages, only_faithfulness, gemma)] = judged
    assert answer == first["questions"][0]["answer"] and only_faithfulness and not gemma
    assert all(re.match(r".+\.(pdf|docx), .+\n", passage) for passage in passages)  # each says where it's from
    earlier.write_text(json.dumps(first | {"dataset": "another"}), encoding="utf-8")
    with pytest.raises(SystemExit):
        evaluate("--faithfulness", "--answers", str(earlier))


def test_the_answers_of_an_earlier_run_can_be_checked_again(evaluate, gemini, tmp_path, capsys):
    earlier = tmp_path / "earlier.json"
    earlier.write_text(json.dumps(evaluate("--questions", "6")), encoding="utf-8")
    gemini.prompts.clear()
    gemini.unsupported = ["Something else."]
    evaluate("--questions", "6", "--answers", str(earlier), "--recheck")
    assert gemini.prompts == [] and re.search(r"warned_answerable +1\n", capsys.readouterr().out)


def test_follow_ups_are_searched_as_asked_and_written_out(evaluate, monkeypatch):
    full = {each.then: each.means.question for each in load_follow_ups()}
    monkeypatch.setattr(run, "write_out", lambda earlier, asked: (full[asked], None))
    report = evaluate("--follow-ups")
    metrics = report["metrics"]
    assert set(metrics) == {
        "as_asked_recall_at_5", "as_asked_mrr", "written_out_recall_at_5", "written_out_mrr",
    }
    assert metrics["written_out_recall_at_5"] > metrics["as_asked_recall_at_5"]
    assert len(report["follow_ups"]) == 20


# --- The judge ---

def test_the_judge_gives_all_four_scores(gemini, monkeypatch):
    replies = {
        "statements": {"statements": ["Staff get 24 days."]},
        "verdicts": {"statements": [{"statement": "Staff get 24 days.", "reason": "It says so.", "verdict": 1}]},
        "question": {"question": "How many days?", "noncommittal": 0},
        "verdict": {"reason": "It helps.", "verdict": 1},
        "classifications": {"classifications": [{"statement": "24 days", "reason": "It says so.", "attributed": 1}]},
    }
    prompts = []

    def write_json(prompt, schema, usage):
        prompts.append(prompt)
        fields = set(schema["properties"])
        for reply in replies.values():
            if set(reply) == fields and ("statements" not in fields or ("$defs" in schema) == isinstance(reply["statements"][0], dict)):
                return json.dumps(reply)
        raise AssertionError(f"no reply for {fields}")

    monkeypatch.setattr(ai, "write_json", write_json)
    scores = judge_score("How many days?", "Staff get 24 days [1].", "24 days", ["Staff get 24 days."])
    assert scores == {
        "faithfulness": 1.0, "answer_relevancy": 1.0, "context_precision": 1.0, "context_recall": 1.0,
    }
    assert not any("[1]" in prompt for prompt in prompts)
    before = len(prompts)
    only = judge_score("How many days?", "Staff get 24 days [1].", "24 days", ["Staff get 24 days."], True)
    assert only == {"faithfulness": 1.0} and len(prompts) == before + 2


def test_the_judge_asks_again_when_a_reply_does_not_fit(monkeypatch):
    from pydantic import BaseModel

    class Verdict(BaseModel):
        verdict: int

    replies = iter(["not json", '{"verdict": 1}'])
    monkeypatch.setattr(ai, "write_json", lambda prompt, schema, usage: next(replies))
    assert Judge().generate("?", Verdict).verdict == 1


def test_gemma_judges_without_a_schema_and_waits_for_each_request(monkeypatch):
    from google.genai import errors
    from pydantic import BaseModel

    from evals import judge

    class Verdict(BaseModel):
        verdict: int

    busy = errors.APIError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
    replies, waits, asked = [busy, "```json\n{\"verdict\": 1}\n```"], [], []

    def generate_content(model, contents, config):
        asked.append((model, config.response_json_schema))
        if isinstance(reply := replies.pop(0), Exception):
            raise reply
        return SimpleNamespace(text=reply)

    monkeypatch.setattr(ai, "client", lambda: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    monkeypatch.setattr(judge, "sleep", waits.append)
    assert Judge(judge.ask_gemma).generate("?", Verdict).verdict == 1
    assert asked == [("gemma-4-31b-it", None)] * 2 and waits == [20]
