"""Whether each part of the service works: for the admins' Status page, and for whatever raises the alarm."""
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import ai, mail, storage
from app.auth import Admin, OrganisationDb
from app.db import SessionLocal, problem_with_database
from app.errors import ApiError
from app.extract import FAILURES
from app.models import IngestionJob, ServiceCount, WorkerStatus
from app.security import now
from app.worker import SERVICE_FAULTS, STALE

router = APIRouter(tags=["status"])
public = APIRouter(tags=["health"])

LOOK_SECONDS = 60  # how long an answer is used again, so that asking often costs nothing
RECENT = timedelta(hours=3)
DAY = timedelta(hours=24)
ENOUGH_FAILURES = 3  # fewer can be bad luck
LONG_WAIT = timedelta(minutes=30)
NEARLY_FULL = 0.8  # of the connections that the database allows


class Part(BaseModel):
    name: str
    status: Literal["ok", "problem"]
    detail: str
    counted: bool = False  # whether failed_share applies to this part
    failed_share: float | None = None  # of the last 24 hours; null if it wasn't used


class Queue(BaseModel):
    waiting: int
    running: int
    waiting_since: datetime | None  # the oldest one


class Failure(BaseModel):
    code: str
    message: str
    ours: bool  # false if it's the file, such as a scan
    count: int


class Uploads(BaseModel):
    """The organisation's own, that finished in the last 24 hours."""

    ready: int
    failed: int
    failures: list[Failure]


class StatusOut(BaseModel):
    status: Literal["ok", "problem"]
    checked_at: datetime
    parts: list[Part]  # of the whole service
    queue: Queue  # of this organisation
    uploads: Uploads


class Look(BaseModel):
    at: datetime
    parts: list[Part]

    @property
    def problems(self) -> list[Part]:
        return [part for part in self.parts if part.status == "problem"]


def look_at_everything() -> Look:
    with SessionLocal() as db:
        if problem := problem_with_database(db):
            return Look(at=now(), parts=[Part(name="Database", status="problem", detail=problem)])
        parts = [database(db), *worker_and_queue(db)]
        used = {part: usage(db, part) for part in ("uploads", "storage", "gemini_search", "gemini_answers", "email")}
    # Outside the session, because these wait for other services.
    parts += [
        judge("Reading uploads", used["uploads"]),
        judge("File storage", used["storage"], probe(storage.check_access)),
    ]
    gemini = probe(ai.check_access)
    parts += [
        judge("Gemini for searching and uploads", used["gemini_search"], gemini),
        judge("Gemini for answers", used["gemini_answers"], gemini),
    ]
    if mail.is_on():
        parts.append(judge("Email", used["email"], probe(mail.check_access)))
    return Look(at=now(), parts=parts)


def database(db: Session) -> Part:
    used, allowed = db.execute(text(
        "SELECT sum(numbackends)::int, current_setting('max_connections')::int FROM pg_stat_database"
    )).one()
    return Part(
        name="Database", status="problem" if used > NEARLY_FULL * allowed else "ok",
        detail=f"{used / allowed:.0%} of its connections in use",
    )


def worker_and_queue(db: Session) -> list[Part]:
    worker = db.scalar(select(WorkerStatus))
    if not worker:
        return [Part(name="Worker", status="problem", detail="It hasn't started yet")]
    silent = now() - worker.seen_at
    waited = worker.seen_at - worker.waiting_since if worker.waiting_since else timedelta()
    return [
        Part(
            name="Worker", status="problem" if silent > STALE else "ok",
            detail=f"No sign of life for {minutes(silent)}" if silent > STALE else "Running",
        ),
        Part(
            name="Queue", status="problem" if waited > LONG_WAIT else "ok",
            detail=f"An upload has waited for {minutes(waited)}" if waited > LONG_WAIT else "No upload has waited long",
        ),
    ]


class Used(BaseModel):
    failed_lately: int
    last_ok_at: datetime | None
    last_failed_at: datetime | None
    last_problem: str | None
    failed_share: float | None


def usage(db: Session, part: str) -> Used:
    rows = db.scalars(
        select(ServiceCount).where(ServiceCount.part == part, ServiceCount.hour > now() - DAY).order_by(ServiceCount.hour)
    ).all()
    total = sum(row.ok + row.failed for row in rows)
    return Used(
        failed_lately=sum(row.failed for row in rows if row.hour > now() - RECENT),
        last_ok_at=max((row.last_ok_at for row in rows if row.last_ok_at), default=None),
        last_failed_at=max((row.last_failed_at for row in rows if row.last_failed_at), default=None),
        last_problem=next((row.last_problem for row in reversed(rows) if row.last_problem), None),
        failed_share=round(sum(row.failed for row in rows) / total, 3) if total else None,
    )


def judge(name: str, used: Used, problem_now: str | None = None) -> Part:
    """A part is down if it fails right now, or if it failed several times and hasn't worked since."""
    down = used.failed_lately >= ENOUGH_FAILURES and (not used.last_ok_at or used.last_ok_at < used.last_failed_at)
    if problem := problem_now or (used.last_problem if down else None):
        return Part(name=name, status="problem", detail=problem, counted=True, failed_share=used.failed_share)
    return Part(name=name, status="ok", detail="Works", counted=True, failed_share=used.failed_share)


def probe(call: Callable[[], object]) -> str | None:
    try:
        call()
    except storage.StorageUnavailable:
        return "It can't be reached or refuses requests"
    except (ai.AIUnavailable, ai.AIRefused) as error:
        return ai.explain(error)
    except mail.MailUnavailable as error:
        return str(error)
    return None


def minutes(time: timedelta) -> str:
    whole = int(time.total_seconds() // 60)
    return f"{whole} minute{'' if whole == 1 else 's'}" if whole < 120 else f"{whole // 60} hours"


last_look: Look | None = None
looking = threading.Lock()


def look() -> Look:
    """At most one real look a minute. Meanwhile, and while someone else is looking, the last one counts."""
    global last_look
    if last_look and now() - last_look.at < timedelta(seconds=LOOK_SECONDS):
        return last_look
    if looking.acquire(blocking=last_look is None):
        try:
            if not last_look or now() - last_look.at >= timedelta(seconds=LOOK_SECONDS):
                last_look = look_at_everything()
        finally:
            looking.release()
    return last_look


@public.get("/statusz")
def statusz() -> dict[str, str]:
    """Every part works. If not, a 503 names those that don't. Anyone can read this, so it says no more than that."""
    if problems := look().problems:
        raise ApiError(503, "not_healthy", "Not working: " + ", ".join(part.name for part in problems))
    return {"status": "ok"}


@router.get("/status")
def get_status(member: Admin, db: OrganisationDb) -> StatusOut:
    """The service, and this organisation's uploads."""
    found = look()
    waiting, running, since = db.execute(select(
        func.count().filter(IngestionJob.status == "queued"), func.count().filter(IngestionJob.status == "running"),
        func.min(IngestionJob.created_at).filter(IngestionJob.status == "queued"),
    ).where(IngestionJob.org_id == member.org_id)).one()
    finished = db.execute(
        select(IngestionJob.status, IngestionJob.error_code, func.count())
        .where(IngestionJob.org_id == member.org_id, IngestionJob.finished_at > func.now() - DAY)
        .group_by(IngestionJob.status, IngestionJob.error_code).order_by(func.count().desc(), IngestionJob.error_code)
    ).all()
    failures = [
        Failure(code=code, message=FAILURES.get(code, FAILURES["internal_error"]), ours=code in SERVICE_FAULTS, count=count)
        for status, code, count in finished if status == "failed"
    ]
    return StatusOut(
        status="problem" if found.problems else "ok", checked_at=found.at, parts=found.parts,
        queue=Queue(waiting=waiting, running=running, waiting_since=since),
        uploads=Uploads(
            ready=sum(count for status, _, count in finished if status == "succeeded"),
            failed=sum(failure.count for failure in failures), failures=failures,
        ),
    )
