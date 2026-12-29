"""Find the passages that best match a question.

Two searches can run side by side. Embeddings find passages that say the same thing in other words. Keyword search finds
exact names, codes and numbers, which embeddings often miss.
"""
import time
from dataclasses import dataclass, replace
from datetime import date
from functools import lru_cache
from typing import Annotated, Literal
from uuid import UUID, uuid4

import numpy as np
from fastapi import APIRouter
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import ColumnElement, Text, cast, func, literal_column, select, text
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.orm import Session

from app import ai
from app.auth import Member, no_nul
from app.config import EMBEDDING_MODEL, SEARCH_MODE
from app.db import organisation_session
from app.documents import Tag
from app.models import Chunk, Document, QueryRun, QueryRunChunk
from app.spending import Searcher

router = APIRouter(tags=["questions"])

Question = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000), AfterValidator(no_nul)
]


CANDIDATES = 50  # how far down each of the two searches looks
RANK_OFFSET = 60  # the usual constant for reciprocal rank fusion
SURE_PLACES = 2  # the best few of each search always come first

Mode = Literal["dense", "keyword", "hybrid"]


@dataclass(frozen=True)
class Passage:
    chunk_id: UUID
    document_id: UUID
    document_name: str
    page_start: int | None
    page_end: int | None
    section_path: str | None
    content: str
    dense_rank: int | None = None
    keyword_rank: int | None = None
    rrf: float | None = None  # only when two searches were joined


class Filters(BaseModel):
    """Which documents to look in. Without any of these, all of them."""

    model_config = ConfigDict(extra="forbid")

    document_ids: list[UUID] = Field([], max_length=100)
    tags: list[Tag] = Field([], max_length=20, description="Documents with at least one of these")
    date_from: date | None = Field(None, description="A document without a date is left out")
    date_to: date | None = Field(None, description="This day included")

    @model_validator(mode="after")
    def dates_in_order(self) -> "Filters":
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from can't be after date_to")
        return self

    def used(self) -> dict:
        return self.model_dump(mode="json", exclude_defaults=True)

    def conditions(self, org_id: UUID) -> list[ColumnElement[bool]]:
        """What to ask of a chunk."""
        wanted = [
            *([Document.id.in_(self.document_ids)] if self.document_ids else []),
            *([Document.tags.overlap(self.tags)] if self.tags else []),
            *([Document.document_date >= self.date_from] if self.date_from else []),
            *([Document.document_date <= self.date_to] if self.date_to else []),
        ]
        return [Chunk.document_id.in_(select(Document.id).where(Document.org_id == org_id, *wanted))] if wanted else []


EVERYTHING = Filters()

PASSAGE = (
    Chunk.id, Chunk.document_id, Document.filename, Chunk.page_start, Chunk.page_end, Chunk.section_path, Chunk.content,
)


def nearest_passages(
    db: Session, org_id: UUID, vector: list[float] | np.ndarray, limit: int, filters: Filters = EVERYTHING
) -> list[Passage]:
    # Without this, the index can stop before it has met enough of a small organisation's passages.
    db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    # At the default of 40 the index now and then misses a close passage, and which one varies from build to build.
    db.execute(text("SET LOCAL hnsw.ef_search = 200"))
    distance = Chunk.embedding.cosine_distance(vector)
    if chosen := filters.conditions(org_id):
        # The index gives up after 20,000 passages, which may be before it reaches the few that were chosen. It can't be
        # used to sort by a sum, so this compares every chosen passage instead.
        distance = distance + literal_column("0")
    nearest = (
        select(Chunk.id, distance.label("distance"))
        # Vectors from different models can't be compared.
        .where(Chunk.org_id == org_id, Chunk.embedding_model == EMBEDDING_MODEL, *chosen)
        .order_by("distance")
        .limit(limit)
        .subquery()
    )
    rows = db.execute(
        select(*PASSAGE)
        .join(nearest, nearest.c.id == Chunk.id)
        .join(Document, Document.id == Chunk.document_id)
        # Equally close passages keep the same order every time, even after a document is processed again.
        .order_by(nearest.c.distance, Document.filename, Chunk.chunk_index)
    )
    return [Passage(*row, dense_rank=rank) for rank, row in enumerate(rows, start=1)]


def matching_passages(
    db: Session, org_id: UUID, question: str, limit: int, filters: Filters = EVERYTHING
) -> list[Passage]:
    """Passages that share words with the question. Those with more of them, closer together, come first."""
    # PostgreSQL would ask for every word of the question, and few passages have them all. One is enough to be ranked.
    words = cast(
        func.replace(cast(func.plainto_tsquery(literal_column("'english'"), question), Text), "&", "|"), TSQUERY
    )
    rows = db.execute(
        select(*PASSAGE)
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.org_id == org_id, Chunk.search_vector.op("@@")(words), *filters.conditions(org_id))
        .order_by(func.ts_rank_cd(Chunk.search_vector, words).desc(), Document.filename, Chunk.chunk_index)
        .limit(limit)
    )
    return [Passage(*row, keyword_rank=rank) for rank, row in enumerate(rows, start=1)]


def join_rankings(dense: list[Passage], keyword: list[Passage]) -> list[Passage]:
    """Reciprocal rank fusion: join the two lists by place, because their scores aren't on the same scale.

    Fusion alone favours whatever is in both lists. The one passage with an exact code can top the keyword search and
    still lose to a dozen so-so passages that are in both, so the best few of each search go first.
    """
    keyword_ranks = {passage.chunk_id: passage.keyword_rank for passage in keyword}
    seen = {passage.chunk_id for passage in dense}
    joined = [replace(passage, keyword_rank=keyword_ranks.get(passage.chunk_id)) for passage in dense]
    joined += [passage for passage in keyword if passage.chunk_id not in seen]
    joined = [
        replace(passage, rrf=sum(1 / (RANK_OFFSET + rank) for rank in ranks(passage))) for passage in joined
    ]
    return sorted(joined, key=lambda passage: (min(ranks(passage)) > SURE_PLACES, -passage.rrf))


def ranks(passage: Passage) -> list[int]:
    return [rank for rank in (passage.dense_rank, passage.keyword_rank) if rank]


def best_passages(
    db: Session, org_id: UUID, question: str, vector: list[float] | np.ndarray | None, limit: int, mode: Mode,
    filters: Filters = EVERYTHING,
) -> list[Passage]:
    """The vector is only needed when searching by meaning."""
    if mode == "dense":
        return nearest_passages(db, org_id, vector, limit, filters)
    if mode == "keyword":
        return matching_passages(db, org_id, question, limit, filters)
    return join_rankings(
        nearest_passages(db, org_id, vector, CANDIDATES, filters),
        matching_passages(db, org_id, question, CANDIDATES, filters),
    )[:limit]


@lru_cache(maxsize=1000)
def question_vector(question: str) -> np.ndarray:
    """Asking the same thing again needs no call to Gemini. As an array, 1,000 of them take about 6 MB."""
    return np.array(ai.embed_question(question), dtype=np.float32)


def find(
    member: Member, question: str, limit: int, mode: Mode = SEARCH_MODE, filters: Filters = EVERYTHING
) -> tuple[list[Passage], int]:
    """The passages, best first, and how many milliseconds it took to find them."""
    started = time.perf_counter()
    vector = None if mode == "keyword" else question_vector(question)
    with organisation_session(member.org_id) as db:
        passages = best_passages(db, member.org_id, question, vector, limit, mode, filters)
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
            run_id=run.id, org_id=run.org_id, dense_rank=passage.dense_rank, keyword_rank=passage.keyword_rank,
            rrf_score=passage.rrf, in_prompt=in_prompt,
            chunk_id=passage.chunk_id if passage.chunk_id in kept else None,
        )
        for passage in passages
    )


def still_there(db: Session, model: type[Chunk] | type[Document], ids: set[UUID]) -> set[UUID]:
    """Which rows haven't been deleted since they were read. Holds them until the transaction ends."""
    return set(db.scalars(select(model.id).where(model.id.in_(ids)).with_for_update(read=True, key_share=True)))


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Question
    top_k: int = Field(5, ge=1, le=50)
    mode: Mode = SEARCH_MODE
    filters: Filters = EVERYTHING


class Scores(BaseModel):
    dense_rank: int | None  # its place when searching by meaning
    keyword_rank: int | None  # its place when searching by words
    rrf: float | None  # the two places joined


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
def search(body: SearchRequest, member: Searcher) -> SearchOut:
    """Ranked passages, with no written answer."""
    passages, took = find(member, body.query, body.top_k, body.mode, body.filters)
    run = QueryRun(
        id=uuid4(), org_id=member.org_id, user_id=member.user_id, query_text=body.query, retrieval_ms=took,
        total_ms=took, config={
            "mode": body.mode, "embedding_model": EMBEDDING_MODEL, "top_k": body.top_k, "filters": body.filters.used(),
        },
    )
    with organisation_session(member.org_id) as db:
        log_run(db, run, passages, in_prompt=False)
        db.commit()
    return SearchOut(query_run_id=run.id, results=[
        Result(**vars(passage), scores=Scores(**vars(passage))) for passage in passages
    ])
