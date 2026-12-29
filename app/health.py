"""How the service itself is doing. It counts what worked and what failed, and knows nothing about any organisation.

The counts are kept in memory first and written every few seconds, so that nobody waits for them.
"""
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.logs import log
from app.models import ServiceCount
from app.security import now

WRITE_SECONDS = 15
KEEP = timedelta(days=7)


@dataclass
class Tally:
    ok: int = 0
    failed: int = 0
    last_ok_at: datetime | None = None
    last_failed_at: datetime | None = None
    last_problem: str | None = None


tallies: dict[tuple[str, datetime], Tally] = {}  # for each part and hour, since they were last written
lock = threading.Lock()


def went_well(part: str) -> None:
    count(part, None)


def went_wrong(part: str, problem: str) -> None:
    """The problem is shown to admins of every organisation, so it must never hold customer text."""
    count(part, problem)


def count(part: str, problem: str | None) -> None:
    moment = now()
    with lock:
        tally = tallies.setdefault((part, moment.replace(minute=0, second=0, microsecond=0)), Tally())
        if problem is None:
            tally.ok, tally.last_ok_at = tally.ok + 1, moment
        else:
            tally.failed, tally.last_failed_at, tally.last_problem = tally.failed + 1, moment, problem


def write_counts(open_session: Callable[[], Session]) -> None:
    with lock:
        waiting = dict(tallies)
        tallies.clear()
    if not waiting:
        return
    try:
        with open_session() as db:
            for (part, hour), tally in sorted(waiting.items()):  # always in the same order, so two writers can't deadlock
                new = insert(ServiceCount).values(part=part, hour=hour, **vars(tally))
                db.execute(new.on_conflict_do_update(index_elements=["part", "hour"], set_={
                    "ok": ServiceCount.ok + new.excluded.ok,
                    "failed": ServiceCount.failed + new.excluded.failed,
                    # greatest() ignores empty values
                    "last_ok_at": func.greatest(ServiceCount.last_ok_at, new.excluded.last_ok_at),
                    "last_failed_at": func.greatest(ServiceCount.last_failed_at, new.excluded.last_failed_at),
                    "last_problem": func.coalesce(new.excluded.last_problem, ServiceCount.last_problem),
                }))
            db.execute(delete(ServiceCount).where(ServiceCount.hour < func.now() - KEEP))
            db.commit()
    except Exception:  # most likely the database is down, which shows up by itself
        log.exception("could not write the service counts")


@contextmanager
def writing_counts(open_session: Callable[[], Session]) -> Iterator[None]:
    stopping = threading.Event()

    def run() -> None:
        while not stopping.wait(WRITE_SECONDS):
            write_counts(open_session)
        write_counts(open_session)

    thread = threading.Thread(target=run, name="service counts")
    thread.start()
    try:
        yield
    finally:
        stopping.set()
        thread.join()
