"""Find the passages closest in meaning to a question."""
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated
from uuid import UUID, uuid4

import numpy as np
from fastapi import APIRouter
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import ai
from app.auth import CurrentMember, Member, no_nul
from app.config import EMBEDDING_MODEL
from app.db import organisation_session
from app.models import Chunk, Document, QueryRun, QueryRunChunk

router = APIRouter(tags=["questions"])

Question = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000), AfterValidator(no_nul)
]


@dataclass(frozen=True)
class Passage:
    chunk_id: UUID
    document_id: UUID
    document_name: str
    page_start: int | None
    page_end: int | None
    section_path: str | None
    content: str


def nearest_passages(db: Session, org_id: UUID, vector: list[float], limit: int) -> list[Passage]:
    # Without this, the index can stop before it has met enough of a small organisation's passages.
    db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    nearest = (
        select(Chunk, Chunk.embedding.cosine_distance(vector).label("distance"))
        # Vectors from different models can't be compared.
        .where(Chunk.org_id == org_id, Chunk.embedding_model == EMBEDDING_MODEL)
        .order_by("distance")
        .limit(limit)
        .subquery()
    )
    rows = db.execute(
        select(
            nearest.c.id, nearest.c.document_id, Document.filename, nearest.c.page_start, nearest.c.page_end,
            nearest.c.section_path, nearest.c.content,
        )
        .join(Document, Document.id == nearest.c.document_id)
        # Equally close passages keep the same order every time, even after a document is processed again.
        .order_by(nearest.c.distance, Document.filename, nearest.c.chunk_index)
    )
    return [Passage(*row) for row in rows]


@lru_cache(maxsize=1000)
def question_vector(question: str) -> np.ndarray:
    """Asking the same thing again needs no call to Gemini. As an array, 1,000 of them take about 6 MB."""
    return np.array(ai.embed_question(question), dtype=np.float32)


def find(member: Member, question: str, limit: int) -> tuple[list[Passage], int]:
    """The passages, best first, and how many milliseconds it took to find them."""
    started = time.perf_counter()
    vector = question_vector(question)
    with organisation_session(member.org_id) as db:
        passages = nearest_passages(db, member.org_id, vector, limit)
    return passages, milliseconds_since(started)


def milliseconds_since(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def log_run(db: Session, run: QueryRun, passages: list[Passage], in_prompt: bool) -> None:
    """Record a search or question. The caller commits."""
    db.add(run)
    db.flush()
    kept = still_there(db, Chunk, {passage.chunk_id for passage in passages})
    db.add_all(
        QueryRunChunk(
            run_id=run.id, org_id=run.org_id, dense_rank=rank, in_prompt=in_prompt,
            chunk_id=passage.chunk_id if passage.chunk_id in kept else None,
        )
        for rank, passage in enumerate(passages, start=1)
    )


def still_there(db: Session, model: type[Chunk] | type[Document], ids: set[UUID]) -> set[UUID]:
    """Which rows haven't been deleted since they were read. Holds them until the transaction ends."""
    return set(db.scalars(select(model.id).where(model.id.in_(ids)).with_for_update(read=True, key_share=True)))


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Question
    top_k: int = Field(5, ge=1, le=50)


class Scores(BaseModel):
    dense_rank: int


class Result(BaseModel):
    chunk_id: UUID
    document_id: UUID
    document_name: str
    page_start: int | None
    page_end: int | None
    section_path: str | None
    content: str
    scores: Scores


class SearchOut(BaseModel):
    query_run_id: UUID
    results: list[Result]


@router.post("/search")
def search(body: SearchRequest, member: CurrentMember) -> SearchOut:
    """Ranked passages, with no written answer."""
    passages, took = find(member, body.query, body.top_k)
    run = QueryRun(
        id=uuid4(), org_id=member.org_id, user_id=member.user_id, query_text=body.query, retrieval_ms=took,
        total_ms=took, config={"mode": "dense", "embedding_model": EMBEDDING_MODEL, "top_k": body.top_k},
    )
    with organisation_session(member.org_id) as db:
        log_run(db, run, passages, in_prompt=False)
        db.commit()
    return SearchOut(query_run_id=run.id, results=[
        Result(**vars(passage), scores=Scores(dense_rank=rank)) for rank, passage in enumerate(passages, start=1)
    ])
