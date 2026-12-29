"""The background worker: reads uploaded files and makes them searchable. Run it with: python -m app.worker

Jobs wait in PostgreSQL, so nothing is lost in a restart, and several workers can share the queue.
"""
import hashlib
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Row, delete, exists, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as insert_new
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import ai, health, storage
from app.config import EMBEDDING_MODEL, daily_budget, required
from app.db import problem_with_database, sessions
from app.extract import FAILURES, ChunkText, UnreadableFile, extract, make_chunks
from app.logs import log, set_up_logging
from app.models import Chunk, Document, IngestionJob, SavedEmbedding, WorkerStatus
from app.spending import add_spending, embedding_cost, over_budget

MAX_ATTEMPTS = 3
STALE = timedelta(minutes=10)  # a running job with no sign of life for this long lost its worker
POLL_SECONDS = 2
BUSY_SECONDS = 60  # Gemini's limits are counted by the minute
MAX_WAITS = 5  # in a row, before the attempt counts as failed
REPORT_SECONDS = 30
SERVICE_FAULTS = {  # failures that no other file would have avoided
    "storage_unavailable", "embedding_unavailable", "embedding_refused", "worker_stopped", "internal_error",
}
last_report = float("-inf")


@dataclass(frozen=True)
class Claim:
    """This worker's hold on a job. The attempt number tells it apart from a later worker's."""

    job_id: UUID
    org_id: UUID
    document_id: UUID
    attempt: int


class ClaimLost(Exception):
    """The document was deleted, or another worker took over because this one was silent for too long."""


class OverBudget(Exception):
    """The organisation has used up its limit for today."""


def open_session(org_id: UUID | None = None) -> Session:
    return sessions("WORKER_DATABASE_URL")(info={"org_id": org_id})


def report() -> None:
    """A sign of life with the state of the whole queue, for the Status page. At most one every REPORT_SECONDS."""
    global last_report
    if time.monotonic() - last_report < REPORT_SECONDS:
        return
    due = IngestionJob.status == "queued", IngestionJob.run_after <= func.now()
    with open_session() as db:
        # Since when the first one could have been processed. A job that waits before its next attempt isn't due yet.
        waiting_since = db.scalar(select(func.min(IngestionJob.run_after)).where(*due))
        values = {"seen_at": func.now(), "waiting_since": waiting_since}
        db.execute(insert_new(WorkerStatus).values(id=1, **values).on_conflict_do_update(
            index_elements=["id"], set_=values,
        ))
        db.commit()
    last_report = time.monotonic()


def claim_next() -> Claim | None:
    """Take the next waiting job. SKIP LOCKED stops two workers from taking the same one."""
    next_job = (
        select(IngestionJob.id)
        .where(IngestionJob.status == "queued", IngestionJob.run_after <= func.now())
        .order_by(IngestionJob.run_after)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    with open_session() as db:
        row = db.execute(
            update(IngestionJob)
            .where(IngestionJob.id == next_job)
            .values(status="running", locked_at=func.now(), attempts=IngestionJob.attempts + 1, error_code=None)
            .returning(IngestionJob.id, IngestionJob.org_id, IngestionJob.document_id, IngestionJob.attempts)
        ).first()
        db.commit()
    return Claim(*row) if row else None


def update_job(db: Session, claim: Claim, **values) -> None:
    """Change the job, but only while it's still this worker's."""
    changed = db.execute(
        update(IngestionJob)
        .where(
            IngestionJob.id == claim.job_id, IngestionJob.status == "running", IngestionJob.attempts == claim.attempt
        )
        .values(**values)
    )
    if not changed.rowcount:
        raise ClaimLost


def enter_stage(claim: Claim, stage: str) -> None:
    with open_session(claim.org_id) as db:
        update_job(db, claim, stage=stage, locked_at=func.now())
        db.commit()
    report()


def process(claim: Claim, should_stop: Callable[[float], bool]) -> None:
    with open_session(claim.org_id) as db:
        update_job(db, claim, stage="extracting", locked_at=func.now())
        document = db.get(Document, claim.document_id)
        document.status = "processing"
        db.commit()

    blocks, pages = extract(document.mime_type, storage.load(document.storage_key))
    enter_stage(claim, "chunking")
    chunks = make_chunks(blocks)

    def before_batch() -> None:
        enter_stage(claim, "embedding")  # each batch is also a sign of life
        with open_session(claim.org_id) as db:
            if over_budget(db, claim.org_id):
                raise OverBudget

    sizes = {fingerprint(with_section(chunk)): chunk.token_count for chunk in chunks}

    def save(new: dict[str, list[float]]) -> None:
        save_embeddings(claim, new, embedding_cost(sum(sizes[key] for key in new)))

    vectors = embed(
        chunks, document.filename, before_batch, should_stop,
        load_embeddings(claim, document.filename, chunks), save,
    )

    enter_stage(claim, "storing")
    with open_session(claim.org_id) as db:
        # Old chunks make way for the new ones in one step, so a search never sees half a document.
        update_job(db, claim, status="succeeded", finished_at=func.now())
        db.execute(delete(Chunk).where(Chunk.document_id == claim.document_id))
        add_chunks(db, claim.org_id, claim.document_id, chunks, vectors)
        db.execute(delete(SavedEmbedding).where(SavedEmbedding.document_id == claim.document_id))
        db.execute(
            update(Document).where(Document.id == claim.document_id).values(status="ready", page_count=pages)
        )
        db.commit()
    health.went_well("uploads")
    log.info("document ready", extra={"fields": {**fields(claim), "chunks": len(chunks)}})


def embed(
    chunks: list[ChunkText], title: str, before_batch: Callable[[], None] = lambda: None,
    should_stop: Callable[[float], bool] = lambda seconds: True,
    saved: dict[str, list[float]] | None = None, save: Callable[[dict[str, list[float]]], None] = lambda new: None,
) -> list[list[float]]:
    """One vector for each chunk. Those in saved, from an earlier attempt, aren't asked for again.

    While Gemini is busy, wait and carry on with the same batch: starting again would use up its limit again.
    """
    texts = {fingerprint(text): text for text in map(with_section, chunks)}
    vectors, waits = dict(saved or {}), 0
    left = [key for key in texts if key not in vectors]
    while left:
        before_batch()
        batch = left[:ai.BATCH]
        try:
            new = dict(zip(batch, ai.embed_documents([texts[key] for key in batch], title), strict=True))
        except ai.AIUnavailable as error:
            log.warning("gemini is busy", extra={"fields": {
                "reason": str(error), "chunks_done": len(texts) - len(left), "chunks": len(texts),
            }})
            if waits == MAX_WAITS or should_stop(BUSY_SECONDS):
                raise
            waits += 1
        else:
            save(new)
            vectors |= new
            left, waits = left[ai.BATCH:], 0
    return [vectors[fingerprint(with_section(chunk))] for chunk in chunks]


def fingerprint(text: str) -> str:
    """Changes with the text or the model, so an embedding saved before a change in either isn't used after it."""
    return hashlib.sha256(f"{EMBEDDING_MODEL}\n{text}".encode()).hexdigest()


def load_embeddings(claim: Claim, filename: str, chunks: list[ChunkText]) -> dict[str, list[float]]:
    """What Gemini doesn't need to be asked again: passages from an earlier attempt, and passages that haven't changed
    since this document, or another one with its name, was processed.

    The name matters because Gemini is given it with each text. If ai.embed_documents ever words that differently, add to
    the condition below, or old and new embeddings would be mixed.
    """
    with open_session(claim.org_id) as db:
        rows = db.execute(
            select(SavedEmbedding.fingerprint, SavedEmbedding.embedding)
            .where(SavedEmbedding.document_id == claim.document_id)
        ).all()
        unchanged = db.execute(
            select(Chunk.section_path, Chunk.content, Chunk.embedding)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                Document.org_id == claim.org_id, Document.filename == filename,
                Chunk.embedding_model == EMBEDDING_MODEL, Chunk.content.in_({chunk.content for chunk in chunks}),
            )
        ).all()
    if rows or unchanged:
        log.info("reusing embeddings", extra={"fields": {
            **fields(claim), "from_last_attempt": len(rows), "unchanged": len(unchanged),
        }})
    return {
        **{fingerprint(with_section(row)): row.embedding for row in unchanged},
        **{key: vector for key, vector in rows},
    }


def save_embeddings(claim: Claim, new: dict[str, list[float]], cost: Decimal) -> None:
    with open_session(claim.org_id) as db:
        update_job(db, claim, locked_at=func.now())
        db.execute(insert_new(SavedEmbedding).on_conflict_do_nothing(), [
            {"org_id": claim.org_id, "document_id": claim.document_id, "fingerprint": key, "embedding": vector}
            for key, vector in new.items()
        ])
        add_spending(db, claim.org_id, cost)
        db.commit()


def add_chunks(
    db: Session, org_id: UUID, document_id: UUID, chunks: list[ChunkText], vectors: list[list[float]]
) -> None:
    db.execute(insert(Chunk), [
        {
            "org_id": org_id, "document_id": document_id, "chunk_index": index, "embedding": vector,
            "embedding_model": EMBEDDING_MODEL, **vars(chunk),
        }
        for index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True))
    ])


def with_section(chunk: ChunkText | Row) -> str:
    return f"{chunk.section_path}\n{chunk.content}" if chunk.section_path else chunk.content


def fields(claim: Claim) -> dict:
    return {
        "job_id": claim.job_id, "org_id": claim.org_id, "document_id": claim.document_id, "attempt": claim.attempt,
    }


def record_failure(claim: Claim, code: str, try_again: bool) -> None:
    """Queue the job again with a growing wait, or give up and say why."""
    again = try_again and claim.attempt < MAX_ATTEMPTS
    with open_session(claim.org_id) as db:
        if again:
            wait = timedelta(seconds=30 * 4 ** (claim.attempt - 1))
            update_job(db, claim, status="queued", error_code=code, run_after=func.now() + wait)
            document_status = "queued"
        else:
            update_job(db, claim, status="failed", error_code=code, finished_at=func.now())
            # A document that was processed before keeps its old chunks and can still be searched.
            had_chunks = db.scalar(select(exists().where(Chunk.document_id == claim.document_id)))
            document_status = "ready" if had_chunks else "failed"
        db.execute(update(Document).where(Document.id == claim.document_id).values(status=document_status))
        db.commit()
    if code in SERVICE_FAULTS:
        health.went_wrong("uploads", FAILURES[code])
    log.warning("processing failed", extra={"fields": {**fields(claim), "code": code, "try_again": again}})


def run_one(should_stop: Callable[[float], bool] = lambda seconds: True) -> bool:
    """Process one job. False when nothing is waiting."""
    claim = claim_next()
    if not claim:
        return False
    try:
        try:
            process(claim, should_stop)
        except UnreadableFile as error:
            record_failure(claim, error.code, try_again=False)
        except storage.FileMissing:
            record_failure(claim, "file_missing", try_again=False)
        except storage.StorageUnavailable:
            record_failure(claim, "storage_unavailable", try_again=True)
        except OverBudget:
            record_failure(claim, "daily_limit_reached", try_again=False)
        except ai.AIUnavailable:
            record_failure(claim, "embedding_unavailable", try_again=True)
        except ai.AIRefused as error:
            log.error("gemini refused", extra={"fields": {"reason": str(error)}})
            record_failure(claim, "embedding_refused", try_again=False)
        except (ClaimLost, OperationalError):
            raise
        except Exception:
            log.exception("could not process a document", extra={"fields": fields(claim)})
            record_failure(claim, "internal_error", try_again=True)
    except ClaimLost:
        log.info("job no longer ours", extra={"fields": fields(claim)})
    return True


def rescue_stale_jobs() -> None:
    """Put back jobs whose worker died. After three attempts, the file itself is probably what stops the worker."""
    with open_session() as db:
        stale = db.execute(
            select(IngestionJob.id, IngestionJob.org_id, IngestionJob.document_id, IngestionJob.attempts)
            .where(
                IngestionJob.status == "running",
                or_(IngestionJob.locked_at.is_(None), IngestionJob.locked_at < func.now() - STALE),
            )
        ).all()
    for row in stale:
        try:
            record_failure(Claim(*row), "worker_stopped", try_again=True)
        except ClaimLost:
            pass  # it finished after all


def run(should_stop: Callable[[float], bool]) -> None:
    """Work until told to stop. should_stop waits for up to the given seconds."""
    while not should_stop(0):
        try:
            report()
            rescue_stale_jobs()
            busy = run_one(should_stop)
        except Exception:  # most likely the database is down for a moment
            log.exception("worker had a problem")
            busy = False
        if not busy and should_stop(POLL_SECONDS):
            return


def main() -> None:
    set_up_logging()
    daily_budget()  # stop now if it can't be read, not at the first file
    required("GEMINI_API_KEY")
    storage.bucket()
    with open_session() as db:
        problem = problem_with_database(db)
        if not problem and not db.scalar(text("SELECT to_regclass('ingestion_jobs') IS NOT NULL")):
            problem = "The tables aren't there yet. Run the migrations."
    if problem:
        raise SystemExit(problem)

    stopping = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stopping.set())  # finish the current document, then stop
    log.info("worker started")
    with health.writing_counts(open_session):
        run(stopping.wait)
    log.info("worker stopped")


@contextmanager
def in_background() -> Iterator[None]:
    """Work in a thread of the API, for hosts that charge extra for a second service."""
    required("GEMINI_API_KEY")
    stopping = threading.Event()
    thread = threading.Thread(target=run, args=[stopping.wait], name="worker")
    thread.start()
    try:
        yield
    finally:
        stopping.set()
        thread.join()


if __name__ == "__main__":
    main()
