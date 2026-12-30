"""Where answers go wrong in ways that a citation hides: five kinds of trap.

The questions go through the whole system. The claims are for the check alone: half are wrong answers that it must catch,
each with a right one beside it that it must let through. Tune the check on the claims, and use the questions to see
whether that helped, so that it isn't only fitted to its own test.
"""
import json
from dataclasses import dataclass
from pathlib import Path

from app.search import Passage
from evals.dataset import Evidence, Question, holds

HERE = Path(__file__).parent
CASES = ["wrong company", "date or version", "conflicting sources", "partial answer", "wrong document"]


@dataclass(frozen=True)
class HardQuestion:
    question: Question
    case: str
    must: list[list[str]]  # the answer has to contain at least one text of each group
    never: list[str]  # signs of the mistake that the question invites

    def is_right(self, status: str, answer: str) -> bool:
        if not self.question.evidence:
            return status == "insufficient_evidence"
        said = answer.casefold()
        return (
            status == "answered"
            and all(any(text.casefold() in said for text in group) for group in self.must)
            and not any(text.casefold() in said for text in self.never)
        )


@dataclass(frozen=True)
class Claim:
    case: str
    question: str
    sources: list[Evidence]  # words from each passage, which the answer cites as [1], [2] and so on
    answer: str
    holds: bool

    def passages(self, everything: list[Passage]) -> list[Passage]:
        return [
            next(passage for passage in everything if holds(passage.document_name, passage.content, source))
            for source in self.sources
        ]


def load_hard_questions() -> list[HardQuestion]:
    return [
        HardQuestion(
            Question(row["id"], row["question"], row["answer"], tuple(Evidence(**item) for item in row["evidence"])),
            row["case"], row["must"], row["never"],
        )
        for row in json.loads((HERE / "hard_questions.json").read_text(encoding="utf-8"))
    ]


def load_claims() -> list[Claim]:
    rows = json.loads((HERE / "claims.json").read_text(encoding="utf-8"))
    return [Claim(**{**row, "sources": [Evidence(**item) for item in row["sources"]]}) for row in rows]


def score_questions(results: list[dict]) -> dict[str, dict[str, int]]:
    """Of the wrong answers, the ones without a warning are the dangerous ones."""
    return by_case(results, lambda rows: {
        "questions": len(rows),
        "right": sum(row["right"] for row in rows),
        "wrong_with_a_warning": sum(not row["right"] and row["warned"] for row in rows),
        "wrong_without_a_warning": sum(not row["right"] and not row["warned"] for row in rows),
        "right_with_a_warning": sum(row["right"] and row["warned"] for row in rows),
    })


def score_claims(results: list[dict]) -> dict[str, dict[str, int]]:
    return by_case(results, lambda rows: {
        "wrong": sum(not row["holds"] for row in rows),
        "caught": sum(not row["holds"] and row["doubted"] is True for row in rows),
        "right": sum(row["holds"] for row in rows),
        "passed": sum(row["holds"] and row["doubted"] is False for row in rows),
        "unchecked": sum(row["doubted"] is None for row in rows),
    })


def by_case(results: list[dict], count) -> dict[str, dict[str, int]]:
    scores = {case: count(rows) for case in CASES if (rows := [row for row in results if row["case"] == case])}
    return {**scores, "all": count(results)}
