"""The fixed test set: made-up company documents, and questions about them.

A question is labelled with the exact words that answer it, not with a chunk's ID, because IDs change whenever a file is
processed again. Raise VERSION after any change to the documents or questions: scores from different versions can't be
compared.
"""
import io
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import docx
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate

from app.extract import DOCX, PDF

VERSION = "tumaini-foods-2"
HERE = Path(__file__).parent


@dataclass(frozen=True)
class Evidence:
    document: str
    text: str


@dataclass(frozen=True)
class Question:
    id: int
    question: str
    answer: str | None  # None when the documents don't answer it
    evidence: tuple[Evidence, ...]


def load_questions() -> list[Question]:
    rows = json.loads((HERE / "questions.json").read_text(encoding="utf-8"))
    return [Question(**{**row, "evidence": tuple(Evidence(**item) for item in row["evidence"])}) for row in rows]


@dataclass(frozen=True)
class FollowUp:
    asked: str
    answered: str
    then: str  # the follow-up, which makes little sense by itself
    means: Question  # one of the hundred, which has its evidence


def load_follow_ups() -> list[FollowUp]:
    questions = {question.id: question for question in load_questions()}
    rows = json.loads((HERE / "follow_ups.json").read_text(encoding="utf-8"))
    return [FollowUp(**{**row, "means": questions[row["means"]]}) for row in rows]


def load_documents() -> list[tuple[str, str, bytes]]:
    """Name, type and content of each file. They are kept as text, so that a change to one is easy to review."""
    documents = []
    for source in sorted((HERE / "documents").glob("*.txt")):
        name = source.stem  # "Price list.docx.txt" becomes "Price list.docx"
        lines = source.read_text(encoding="utf-8").splitlines()
        is_pdf = name.endswith(".pdf")
        documents.append((name, PDF if is_pdf else DOCX, make_pdf(lines) if is_pdf else make_docx(lines)))
    return documents


def make_pdf(lines: list[str]) -> bytes:
    styles = getSampleStyleSheet()
    story = []
    for line in filter(None, lines):
        if line == "---":
            story.append(PageBreak())
        elif line.startswith("#"):
            story.append(Paragraph(line.lstrip("# "), styles["Heading1"]))
        else:
            story.append(Paragraph(line, styles["BodyText"]))
    file = io.BytesIO()
    SimpleDocTemplate(file).build(story)
    return file.getvalue()


def make_docx(lines: list[str]) -> bytes:
    document = docx.Document()
    table = None
    for line in filter(None, lines):
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            table = table or document.add_table(rows=0, cols=len(cells))
            for cell, text in zip(table.add_row().cells, cells, strict=True):
                cell.text = text
            continue
        table = None
        if heading := re.match(r"(#+) (.+)", line):
            document.add_heading(heading[2], len(heading[1]))
        else:
            document.add_paragraph(line)
    file = io.BytesIO()
    document.save(file)
    return file.getvalue()


def holds(document: str, content: str, evidence: Evidence) -> bool:
    return document == evidence.document and plain(evidence.text) in plain(content)


def plain(text: str) -> str:
    """Letters and digits only, so line breaks and punctuation can't hide a match."""
    return "".join(letter for letter in unicodedata.normalize("NFKC", text).casefold() if letter.isalnum())
