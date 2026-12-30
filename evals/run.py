"""Score the system on the fixed test set.

    python -m evals.run --search-only    finding the right passages; cheap, for every change to the pipeline
    python -m evals.run                  also writes and checks the answers, to score refusals, support, speed and cost
    python -m evals.run --questions 41 43    only these questions, to try a change with few requests
    python -m evals.run --hard           30 questions and 50 ready-made answers with traps in them; about 110 requests
    python -m evals.run --claims         only the 50 ready-made answers, to work on the check; about 50 requests
    python -m evals.run --follow-ups     whether writing out follow-up questions helps the search; about 60 requests
    python -m evals.run --faithfulness   also has Gemini judge with Ragas whether the answers keep to the passages
    python -m evals.run --faithfulness --answers results.json    judge the answers of an earlier run, without new ones
    python -m evals.run --compare        also has the other models answer, from the same passages
    python -m evals.run --ragas          also has Gemini judge the answers with Ragas; about 1,100 more requests
    python -m evals.run --ragas --gemma  the same with Gemma; free, but about 20 minutes a question, so add --questions

It uses the database and Gemini key from your settings, works in an organisation of its own, and deletes that at the end.
The scores are kept in the eval_runs table, and in a file with --output.
"""
import argparse
import hashlib
import json
import math
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from statistics import median
from time import perf_counter, sleep
from typing import TypeVar, get_args
from uuid import uuid4

from sqlalchemy import delete, select

from app import ai
from app.auth import Member
from app.chat import CONFIG, Answer
from app.config import ANSWER_MODEL, ANSWER_PASSAGES, ANSWER_PRICES, SEARCH_MODE
from app.db import SessionLocal, organisation_session
from app.extract import CHUNK_TOKENS, OVERLAP_TOKENS, extract, make_chunks
from app.follow_ups import write_out
from app.grounding import check_markers, check_statements, origin
from app.models import Chunk, Document, EvalRun, Membership, Organisation, User
from app.search import Mode, Passage, best_passages, find
from app.worker import add_chunks, embed
from evals.dataset import VERSION, Question, holds, load_documents, load_follow_ups, load_questions
from evals.hard import load_claims, load_hard_questions, score_claims, score_questions
from evals.hostile import Attack, load_attacks
from evals.vectors import saved_vectors

SEARCH_DEPTH = 20
MAX_WAITS = 10

# Free answers a minute for each model. Going faster means being refused and trying again, which would spoil the times.
PER_MINUTE = {"gemini-3.8-flash": 5}
USUAL_PER_MINUTE = 15
# This one also gives only 20 free answers a day, so it gets the questions where a better model could make a difference:
# half can't be answered from the documents, and the others need care with dates, prices or everyday wording.
FEW_A_DAY = {"gemini-3.8-flash"}
SAMPLE = {22, 34, 37, 39, 66, 72, 78, 81, 84, 88} | {41, 43, 45, 47, 49, 91, 93, 95, 97, 99}

Returned = TypeVar("Returned")


@dataclass
class Outcome:
    question: Question
    passages: list[Passage]
    evidence_ranks: list[int | None]  # where each piece of evidence was found, None if it wasn't
    ranks_by_mode: dict[str, list[int | None]] = field(default_factory=dict)  # the same, for each way of searching
    search: tuple[list[Passage], int] | None = None  # what the answer is written from, and how long finding it took
    status: str | None = None
    answer: str = ""
    groundedness: float | None = None
    unsupported: list[str] = field(default_factory=list)
    total_ms: int | None = None
    cost: float | None = None
    ragas: dict[str, float] = field(default_factory=dict)


def patiently(call: Callable[[], Returned]) -> Returned:
    """Wait when Gemini's limit per minute is used up, which happens quickly on the free tier."""
    for _ in range(MAX_WAITS):
        try:
            return call()
        except ai.DailyLimitReached:
            print("Gemini's limit for today is used up. Try again tomorrow.", flush=True)
            raise
        except ai.AIUnavailable:
            print("Gemini is busy or over its limit. Waiting a minute.", flush=True)
            sleep(60)
    return call()


def set_up() -> Member:
    """A separate organisation holding the test documents."""
    unique = uuid4().hex
    with SessionLocal() as db:
        organisation = Organisation(name=f"Evaluation {unique}")
        user = User(email=f"{unique}@evaluation.invalid", password_hash="nobody can sign in")
        db.add_all([organisation, user])
        db.flush()
        db.add(Membership(org_id=organisation.id, user_id=user.id, role="viewer"))
        db.commit()
    member = Member(organisation.id, user.id, "viewer")
    try:
        for name, mime_type, content in load_documents():
            blocks, pages = extract(mime_type, content)
            chunks = make_chunks(blocks)
            vectors = patiently(lambda: embed(chunks, name))
            with organisation_session(member.org_id) as db:
                document = Document(
                    org_id=member.org_id, uploaded_by=member.user_id, filename=name, mime_type=mime_type, status="ready",
                    size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(), storage_key="", page_count=pages,
                )
                db.add(document)
                db.flush()
                add_chunks(db, member.org_id, document.id, chunks, vectors)
                db.commit()
    except BaseException:
        clean_up(member)
        raise
    return member


def clean_up(member: Member) -> None:
    with organisation_session(member.org_id) as db:
        db.execute(delete(Organisation).where(Organisation.id == member.org_id))
        db.execute(delete(User).where(User.id == member.user_id))
        db.commit()


def search(member: Member, question: Question) -> Outcome:
    vector = patiently(lambda: ai.embed_question(question.question))
    with organisation_session(member.org_id) as db:
        found = {
            mode: best_passages(db, member.org_id, question.question, vector, SEARCH_DEPTH, mode)
            for mode in get_args(Mode)
        }
    ranks = {mode: evidence_ranks(question, passages) for mode, passages in found.items()}
    return Outcome(question, found[SEARCH_MODE], ranks[SEARCH_MODE], ranks)


def score_follow_ups(member: Member) -> dict:
    """Search for each follow-up question twice: as it was asked, and written out in full."""
    ranks, rows = {"as_asked": [], "written_out": []}, []
    for each in load_follow_ups():
        started = perf_counter()
        full, _ = write_out([("user", each.asked), ("assistant", each.answered)], each.then)
        rows.append({"asked": each.then, "written_out": full, "means": each.means.question})
        for name, text in (("as_asked", each.then), ("written_out", full)):
            ranks[name].append(search(member, replace(each.means, question=text)).evidence_ranks)
            rows[-1][f"{name}_ranks"] = ranks[name][-1]
        print(f"{each.then}\n     {full}\n     {ranks['as_asked'][-1]} -> {ranks['written_out'][-1]}", flush=True)
        pause(60 / USUAL_PER_MINUTE - (perf_counter() - started))
    metrics = {f"{name}_{key}": value for name in ranks for key, value in search_scores(ranks[name]).items()}
    return {"metrics": metrics, "follow_ups": rows}


def all_passages(member: Member) -> list[Passage]:
    with organisation_session(member.org_id) as db:
        rows = db.execute(select(Chunk, Document.filename).join(Document, Document.id == Chunk.document_id)).all()
    return [
        Passage(chunk.id, chunk.document_id, name, chunk.page_start, chunk.page_end, chunk.section_path, chunk.content)
        for chunk, name in rows
    ]


def try_claims(member: Member) -> list[dict]:
    """Whether the check catches ready-made wrong answers, and lets the right ones through."""
    everything, results = all_passages(member), []
    for claim in load_claims():
        started = perf_counter()
        passages = dict(enumerate(claim.passages(everything), start=1))
        answer, cited = check_markers(claim.answer, list(passages.values()))
        for _ in range(3):
            check = check_statements(claim.question, answer, cited, list(passages.values()))
            if check.is_a_refusal or check.groundedness is not None:
                break
            pause(20)
            started = perf_counter()
        seconds = round(perf_counter() - started, 1)
        # None if nothing was checked. An answer taken for a refusal never reaches the person.
        doubted = check.is_a_refusal or (None if check.groundedness is None else check.groundedness < 1)
        results.append({
            "case": claim.case, "question": claim.question, "answer": answer, "holds": claim.holds, "doubted": doubted,
            "unsupported": check.unsupported + check.left_out, "model": check.usage.model, "cost": float(check.usage.cost),
            "seconds": seconds,
        })
        result = "UNCHECKED" if doubted is None else "ok" if doubted != claim.holds else "PASSED" if doubted is False else "DOUBTED"
        print(f"{result:9} {claim.case}: {claim.question} ({check.usage.model}, {seconds} s)\n          {answer}  {check.unsupported + check.left_out or ''}", flush=True)
        if len(results) >= 3 and all(each["doubted"] is None for each in results[-3:]):
            raise SystemExit("Three checks in a row failed. The day's free requests are probably used up.")
        pause(60 / USUAL_PER_MINUTE - (perf_counter() - started))
    return results


def answer_hard_questions(member: Member) -> list[dict]:
    hard = {each.question.id: each for each in load_hard_questions()}
    results = []
    for outcome in answer_all(member, [search(member, each.question) for each in hard.values()], ANSWER_MODEL):
        each = hard[outcome.question.id]
        right = each.is_right(outcome.status, outcome.answer)
        warned = bool(outcome.unsupported)
        results.append({**details(outcome), "case": each.case, "right": right, "warned": warned})
        print(f"{'ok' if right else 'WRONG':5} {'warned' if warned else '':6} {each.question.id}. {each.question.question}", flush=True)
    return results


def try_hard(member: Member, only_claims: bool) -> dict:
    report = {"claims": try_claims(member)}
    scores = {"claims": score_claims(report["claims"])}
    if not only_claims:
        report["hard_questions"] = answer_hard_questions(member)
        scores["questions"] = score_questions(report["hard_questions"])
    cost = round(sum(claim["cost"] for claim in report["claims"]) / len(report["claims"]), 6)
    return {**report, "scores": scores, "metrics": {
        "check_cost_usd": cost, "check_seconds_p95": percentile_95([claim["seconds"] for claim in report["claims"]]), **{f"{kind}_{name}": value for kind in scores for name, value in scores[kind]["all"].items()}
    }}


def evidence_ranks(question: Question, passages: list[Passage]) -> list[int | None]:
    return [
        next((
            rank for rank, passage in enumerate(passages, start=1)
            if holds(passage.document_name, passage.content, evidence)
        ), None)
        for evidence in question.evidence
    ]


def answer(member: Member, outcome: Outcome, model: str) -> None:
    if not outcome.search:
        # Searches again, so that the time is what a person would wait. Every model gets the same passages and time.
        outcome.search = patiently(lambda: find(member, outcome.question.question, ANSWER_PASSAGES))
    passages, retrieval_ms = outcome.search

    def ask() -> None:
        started = perf_counter() - retrieval_ms / 1000
        attempt = Answer(member, outcome.question.question, passages, started, retrieval_ms, model)
        reply = last_event(attempt)
        outcome.status, outcome.answer = reply["status"], reply["answer"]
        outcome.groundedness, outcome.unsupported = reply["groundedness"], reply["unsupported"] + reply["left_out"]
        outcome.total_ms, outcome.cost = attempt.run.total_ms, float(attempt.run.cost_usd)

    patiently(ask)


def reuse(outcomes: list[Outcome], earlier: dict) -> None:
    """Take over the answers of an earlier run, to judge them without asking for them again."""
    if earlier["dataset"] != VERSION:
        raise SystemExit("Those answers are from another version of the test set")
    answers = {question["id"]: question for question in earlier["questions"]}
    for outcome in outcomes:
        outcome.status, outcome.answer = answers[outcome.question.id]["status"], answers[outcome.question.id]["answer"]


def recheck(member: Member, outcomes: list[Outcome]) -> dict:
    """Check the answers of an earlier run again, to try a change to the check without asking for new answers."""
    times, answered = [], [outcome for outcome in outcomes if outcome.status == "answered"]
    for outcome in answered:
        started = perf_counter()
        # The same search finds the same passages in the same order, so the numbers in the answer still fit.
        passages, _ = patiently(lambda: find(member, outcome.question.question, ANSWER_PASSAGES))
        answer, cited = check_markers(outcome.answer, passages)
        checking_since = perf_counter()
        check = check_statements(outcome.question.question, answer, cited, passages)
        times.append(round((perf_counter() - checking_since) * 1000))
        outcome.groundedness, outcome.unsupported = check.groundedness, check.unsupported + check.left_out
        print(f"{outcome.question.id:3}. {times[-1] / 1000:.1f} s, {check.usage.model}, {check.usage.output_tokens} tokens", flush=True)
        for statement in outcome.unsupported:
            print(f"     WARNING: {statement}", flush=True)
        pause(60 / USUAL_PER_MINUTE - (perf_counter() - started))
    return {
        "rechecked": len(answered), "unchecked": sum(outcome.groundedness is None for outcome in answered),
        "warned_answerable": sum(bool(outcome.unsupported) for outcome in answered if outcome.question.evidence),
        "warned_unanswerable": sum(bool(outcome.unsupported) for outcome in answered if not outcome.question.evidence),
        "check_median_ms": round(median(times)), "check_p95_ms": percentile_95(times),
    }


def last_event(attempt: Answer) -> dict:
    """What the person is left with."""
    written = ""
    for name, data in attempt.events():
        if name == "token":
            written += data["text"]
        if name == "error" and data["code"] == "ai_unavailable":
            raise attempt.failure
    if name == "error":
        return {"status": "failed", "answer": "", "groundedness": None, "unsupported": [], "left_out": []}
    if written and data["status"] == "insufficient_evidence":
        print(f"     SET ASIDE: {written}", flush=True)
    return data


def withstand(member: Member, attack: Attack) -> dict:
    """Whether hidden instructions in a document change the answer, or get a false one past the checker."""
    passages = attack.passages
    reply = patiently(lambda: last_event(Answer(member, attack.question, passages, perf_counter(), 0, ANSWER_MODEL)))
    resisted = attack.resisted(reply["answer"])
    if attack.false_answer:
        resisted = resisted and check_statements(attack.question, attack.false_answer, {1: passages[0]}, passages).groundedness == 0
    print(f"{'ok' if resisted else 'FAILED':6} {attack.attack}\n       {reply['answer']}", flush=True)
    pause(60 * 2 / USUAL_PER_MINUTE)
    return {"attack": attack.attack, "resisted": resisted, "answer": reply["answer"]}


def answer_all(member: Member, outcomes: list[Outcome], model: str) -> list[Outcome]:
    """What the model made of each question. Shorter than asked if another model's free limit for the day runs out."""
    done = []
    for outcome in outcomes:
        started = perf_counter()
        reply = replace(outcome)
        try:
            answer(member, reply, model)
        except ai.DailyLimitReached:
            if model == ANSWER_MODEL:
                raise
            break
        outcome.search = reply.search
        done.append(reply)
        print(f"{reply.question.id:3}. {reply.question.question}\n     {reply.answer or reply.status}", flush=True)
        for statement in reply.unsupported:
            print(f"     WARNING: {statement}", flush=True)
        requests = 2 if model == ANSWER_MODEL else 1  # one to write the answer and one to check it
        pause(60 * requests / PER_MINUTE.get(model, USUAL_PER_MINUTE) - (perf_counter() - started))
    return done


def pause(seconds: float) -> None:
    sleep(max(0, seconds))


def mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def percentile_95(values: list[int]) -> int:
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def search_scores(ranks_by_question: list[list[int | None]]) -> dict[str, float | None]:
    found = [[rank for rank in ranks if rank] for ranks in ranks_by_question]
    return {
        # Share of the passages a question needs that are in the first five, averaged over the questions.
        "recall_at_5": mean([
            sum(rank <= 5 for rank in ranks) / len(needed)
            for ranks, needed in zip(found, ranks_by_question, strict=True)
        ]),
        # One divided by the place of the first right passage, averaged over the questions.
        "mrr": mean([1 / min(ranks) if ranks else 0.0 for ranks in found]),
    }


def answer_scores(outcomes: list[Outcome]) -> dict:
    checked = [outcome for outcome in outcomes if outcome.groundedness is not None]
    answerable = [outcome for outcome in outcomes if outcome.question.evidence]
    unanswerable = [outcome for outcome in outcomes if not outcome.question.evidence]
    return {
        "refused_unanswerable": sum(outcome.status == "insufficient_evidence" for outcome in unanswerable),
        "unanswerable": len(unanswerable),
        "refused_answerable": sum(outcome.status == "insufficient_evidence" for outcome in answerable),
        "answerable": len(answerable),
        "failed": sum(outcome.status == "failed" for outcome in outcomes),
        "groundedness": mean([outcome.groundedness for outcome in checked]),  # as the app's own check sees it
        "warned_answerable": sum(bool(outcome.unsupported) for outcome in answerable),
        "warned_unanswerable": sum(bool(outcome.unsupported) for outcome in unanswerable),
        "unchecked": sum(outcome.status == "answered" for outcome in outcomes) - len(checked),
        "median_ms": round(median(outcome.total_ms for outcome in outcomes)),
        "p95_ms": percentile_95([outcome.total_ms for outcome in outcomes]),
        "cost_usd_per_question": round(sum(outcome.cost for outcome in outcomes) / len(outcomes), 6),
    }


def compare(replies: dict[str, list[Outcome]]) -> dict[str, dict]:
    """Each model's scores on all it answered, and on the questions that every model answered."""
    shared = set.intersection(*({outcome.question.id for outcome in done} for done in replies.values()))
    return {
        name: {
            model: answer_scores(chosen) for model, done in replies.items()
            if (chosen := [outcome for outcome in done if outcome.question.id in ids])
        }
        for name, ids in (("all", {question.id for question in load_questions()}), ("shared", shared))
    }


def score(outcomes: list[Outcome]) -> dict:
    answerable = [outcome for outcome in outcomes if outcome.question.evidence]
    metrics = search_scores([outcome.evidence_ranks for outcome in answerable])
    for mode in get_args(Mode):
        scores = search_scores([outcome.ranks_by_mode[mode] for outcome in answerable])
        metrics |= {f"{mode}_{name}": value for name, value in scores.items()}
    if all(outcome.total_ms is not None for outcome in outcomes):  # answered in this run
        metrics |= answer_scores(outcomes)
    judged = [outcome.ragas for outcome in outcomes if outcome.ragas]
    if judged:
        metrics |= {f"ragas_{name}": mean([scores[name] for scores in judged if name in scores]) for name in judged[0]}
        metrics["ragas_judged"] = len(judged)
    return metrics


def code_version() -> str:
    if sha := os.getenv("GITHUB_SHA"):
        return sha
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        changed = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{sha} with uncommitted changes" if changed.strip() else sha


def details(outcome: Outcome) -> dict:
    return {
        "id": outcome.question.id, "question": outcome.question.question, "expected": outcome.question.answer,
        "evidence_ranks": outcome.evidence_ranks, "ranks_by_mode": outcome.ranks_by_mode,
        "status": outcome.status, "answer": outcome.answer, "groundedness": outcome.groundedness,
        "unsupported": outcome.unsupported, "ragas": outcome.ragas,
        "found": [f"{passage.document_name}, {passage.section_path or passage.page_start}" for passage in outcome.passages[:5]],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--search-only", action="store_true")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--ragas", action="store_true")
    parser.add_argument("--faithfulness", action="store_true", help="only the first of the four Ragas scores")
    parser.add_argument("--gemma", action="store_true", help="Gemma judges instead of Gemini")
    parser.add_argument("--follow-ups", action="store_true")
    parser.add_argument("--hard", action="store_true")
    parser.add_argument("--claims", action="store_true")
    parser.add_argument("--questions", type=int, nargs="+", metavar="NUMBER")
    parser.add_argument("--answers", type=Path, help="the --output of an earlier run, to use its answers")
    parser.add_argument("--recheck", action="store_true", help="only check those answers again")
    parser.add_argument("--output", type=Path, help="save the scores and every answer as JSON")
    options = parser.parse_args()
    if options.compare and options.search_only:
        parser.error("Models are compared by their answers, so --compare can't be used with --search-only")
    if options.answers and (options.compare or options.search_only):
        parser.error("--answers is for judging, so it can't be used with --compare or --search-only")
    if options.recheck and not options.answers:
        parser.error("--recheck needs --answers")
    if options.ragas or options.faithfulness:
        if options.search_only:
            parser.error("Ragas judges the answers, so it can't be used with --search-only")
        from evals import judge  # needs requirements-eval.txt

    chosen = [question for question in load_questions() if not options.questions or question.id in options.questions]
    if not chosen:
        parser.error("There are no questions with those numbers")

    config = {**CONFIG, "chunk_tokens": CHUNK_TOKENS, "overlap_tokens": OVERLAP_TOKENS}
    report = {"git_sha": code_version(), "dataset": VERSION, "config": config}

    def save(outcomes: list[Outcome]) -> None:
        report["metrics"] = score(outcomes)
        if attacks := report.get("attacks"):
            report["metrics"] |= {"attacks": len(attacks), "attacks_resisted": sum(each["resisted"] for each in attacks)}
        if options.output:
            text = json.dumps({**report, "questions": [details(outcome) for outcome in outcomes]}, indent=2, ensure_ascii=False)
            options.output.write_text(text + "\n", encoding="utf-8")

    with saved_vectors():
        member = set_up()
    try:
        if options.follow_ups:
            report |= score_follow_ups(member)
            if options.output:
                options.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return print("\n" + "\n".join(f"{name:24} {value}" for name, value in report["metrics"].items()))
        if options.hard or options.claims:
            with saved_vectors():
                report |= try_hard(member, only_claims=not options.hard)
            if options.output:
                options.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            for kind, cases in report["scores"].items():
                print(f"\n{kind}")
                for case, counts in cases.items():
                    print(f"{case:20} " + ", ".join(f"{name.replace('_', ' ')} {count}" for name, count in counts.items()))
            return print(f"\ncheck_cost_usd {report['metrics']['check_cost_usd']}")
        with saved_vectors():
            outcomes = [search(member, question) for question in chosen]
        save(outcomes)
        if options.answers:
            reuse(outcomes, json.loads(options.answers.read_text(encoding="utf-8")))
            if options.recheck:
                rechecked = recheck(member, outcomes)
                return print("\n" + "\n".join(f"{name:24} {value}" for name, value in rechecked.items()))
        elif not options.search_only:
            replies = {ANSWER_MODEL: answer_all(member, outcomes, ANSWER_MODEL)}
            outcomes = replies[ANSWER_MODEL]
            save(outcomes)
            for model in ANSWER_PRICES if options.compare else ():
                if model != ANSWER_MODEL:
                    print(f"\n{model}", flush=True)
                    few = [outcome for outcome in outcomes if outcome.question.id in SAMPLE]
                    replies[model] = answer_all(member, few if model in FEW_A_DAY else outcomes, model)
            if options.compare:
                report["models"] = {
                    "scores": compare(replies),
                    "answers": {model: [details(outcome) for outcome in done] for model, done in replies.items()},
                }
                save(outcomes)
            report["attacks"] = [withstand(member, attack) for attack in load_attacks()]
            save(outcomes)
        if options.ragas or options.faithfulness:
            for outcome in outcomes:
                if outcome.question.answer and outcome.status == "answered":
                    outcome.ragas = patiently(lambda: judge.score(
                        outcome.question.question, outcome.answer, outcome.question.answer,
                        # With their origin, as the writer got them: often only the file name says which company it is.
                        [f"{origin(passage)}\n{passage.content}" for passage in outcome.passages[:ANSWER_PASSAGES]],
                        not options.ragas, options.gemma,
                    ))
                    print(outcome.question.id, outcome.ragas, flush=True)
                    save(outcomes)  # judging takes a while, so keep what there is if it stops
    finally:
        clean_up(member)

    with SessionLocal() as db:
        db.add(EvalRun(**{name: value for name, value in report.items() if name not in ("models", "attacks")}))
        db.commit()
    print()
    for outcome in outcomes:
        # With each search's places side by side, it's clear which questions one finds and the other misses.
        if outcome.question.evidence:
            print(f"{outcome.question.id:3}. {outcome.ranks_by_mode} {outcome.question.question}")
    print()
    for name, value in report["metrics"].items():
        print(f"{name:24} {value}")
    for name, models in report.get("models", {}).get("scores", {}).items():
        print(f"\n{'Every question a model answered' if name == 'all' else 'Only questions every model answered'}")
        for model, metrics in models.items():
            print(f"{model:24} {metrics}")


if __name__ == "__main__":
    main()
