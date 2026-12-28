"""Score the system on the fixed test set.

    python -m evals.run --search-only    finding the right passages; cheap, for every change to the pipeline
    python -m evals.run                  also writes the answers, to score refusals, speed and cost
    python -m evals.run --ragas          also has Gemini judge the answers with Ragas; about 1,100 more requests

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
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter, sleep
from typing import TypeVar, get_args
from uuid import uuid4

from sqlalchemy import delete

from app import ai
from app.auth import Member
from app.chat import CONFIG, Answer
from app.config import ANSWER_PASSAGES, SEARCH_MODE
from app.db import SessionLocal, organisation_session
from app.extract import CHUNK_TOKENS, OVERLAP_TOKENS, extract, make_chunks
from app.models import Document, EvalRun, Membership, Organisation, User
from app.search import Mode, Passage, best_passages, find
from app.worker import add_chunks, embed
from evals.dataset import VERSION, Question, holds, load_documents, load_questions
from evals.vectors import saved_vectors

SEARCH_DEPTH = 20
MAX_WAITS = 10

Returned = TypeVar("Returned")


@dataclass
class Outcome:
    question: Question
    passages: list[Passage]
    evidence_ranks: list[int | None]  # where each piece of evidence was found, None if it wasn't
    ranks_by_mode: dict[str, list[int | None]] = field(default_factory=dict)  # the same, for each way of searching
    status: str | None = None
    answer: str = ""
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


def evidence_ranks(question: Question, passages: list[Passage]) -> list[int | None]:
    return [
        next((
            rank for rank, passage in enumerate(passages, start=1)
            if holds(passage.document_name, passage.content, evidence)
        ), None)
        for evidence in question.evidence
    ]


def answer(member: Member, outcome: Outcome) -> None:
    def ask() -> None:
        # Searches again, so that the time is what a person would wait.
        started = perf_counter()
        passages, retrieval_ms = find(member, outcome.question.question, ANSWER_PASSAGES)
        attempt = Answer(member, outcome.question.question, passages, started, retrieval_ms)
        for name, data in attempt.events():
            if name == "error" and data["code"] == "ai_unavailable":
                raise attempt.failure
            if name == "error":
                outcome.status = "failed"
            if name == "done":
                outcome.status, outcome.answer = data["status"], data["answer"]
        outcome.total_ms, outcome.cost = attempt.run.total_ms, float(attempt.run.cost_usd)

    patiently(ask)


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


def score(outcomes: list[Outcome]) -> dict:
    answerable = [outcome for outcome in outcomes if outcome.question.evidence]
    unanswerable = [outcome for outcome in outcomes if not outcome.question.evidence]
    metrics = search_scores([outcome.evidence_ranks for outcome in answerable])
    for mode in get_args(Mode):
        scores = search_scores([outcome.ranks_by_mode[mode] for outcome in answerable])
        metrics |= {f"{mode}_{name}": value for name, value in scores.items()}
    if all(outcome.status for outcome in outcomes):
        metrics |= {
            "refused_unanswerable": sum(outcome.status == "insufficient_evidence" for outcome in unanswerable),
            "unanswerable": len(unanswerable),
            "refused_answerable": sum(outcome.status == "insufficient_evidence" for outcome in answerable),
            "answerable": len(answerable),
            "failed": sum(outcome.status == "failed" for outcome in outcomes),
            "p95_ms": percentile_95([outcome.total_ms for outcome in outcomes]),
            "cost_usd_per_question": round(sum(outcome.cost for outcome in outcomes) / len(outcomes), 6),
        }
    judged = [outcome.ragas for outcome in outcomes if outcome.ragas]
    if judged:
        metrics |= {f"ragas_{name}": mean([scores[name] for scores in judged]) for name in judged[0]}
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
        "status": outcome.status, "answer": outcome.answer, "ragas": outcome.ragas,
        "found": [f"{passage.document_name}, {passage.section_path or passage.page_start}" for passage in outcome.passages[:5]],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--search-only", action="store_true")
    parser.add_argument("--ragas", action="store_true")
    parser.add_argument("--output", type=Path, help="save the scores and every answer as JSON")
    options = parser.parse_args()
    if options.ragas:
        if options.search_only:
            parser.error("Ragas judges the answers, so it can't be used with --search-only")
        from evals import judge  # needs requirements-eval.txt

    config = {**CONFIG, "chunk_tokens": CHUNK_TOKENS, "overlap_tokens": OVERLAP_TOKENS}
    report = {"git_sha": code_version(), "dataset": VERSION, "config": config}

    def save(outcomes: list[Outcome]) -> None:
        report["metrics"] = score(outcomes)
        if options.output:
            text = json.dumps({**report, "questions": [details(outcome) for outcome in outcomes]}, indent=2, ensure_ascii=False)
            options.output.write_text(text + "\n", encoding="utf-8")

    with saved_vectors():
        member = set_up()
    try:
        with saved_vectors():
            outcomes = [search(member, question) for question in load_questions()]
        save(outcomes)
        if not options.search_only:
            for outcome in outcomes:
                answer(member, outcome)
                print(f"{outcome.question.id:3}. {outcome.question.question}\n    {outcome.answer or outcome.status}", flush=True)
            save(outcomes)
        if options.ragas:
            for outcome in outcomes:
                if outcome.question.answer and outcome.status == "answered":
                    outcome.ragas = patiently(lambda: judge.score(
                        outcome.question.question, outcome.answer, outcome.question.answer,
                        [passage.content for passage in outcome.passages[:ANSWER_PASSAGES]],
                    ))
                    print(outcome.question.id, outcome.ragas, flush=True)
                    save(outcomes)  # judging takes a while, so keep what there is if it stops
    finally:
        clean_up(member)

    with SessionLocal() as db:
        db.add(EvalRun(**report))
        db.commit()
    print()
    for outcome in outcomes:
        # With each search's places side by side, it's clear which questions one finds and the other misses.
        if outcome.question.evidence:
            print(f"{outcome.question.id:3}. {outcome.ranks_by_mode} {outcome.question.question}")
    print()
    for name, value in report["metrics"].items():
        print(f"{name:24} {value}")


if __name__ == "__main__":
    main()
