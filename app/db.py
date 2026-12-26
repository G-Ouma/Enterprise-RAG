"""Database sessions, and the organisation each one is allowed to see."""
from collections.abc import Iterator
from functools import cache
from uuid import UUID

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import database_url

MIN_PGVECTOR = (0, 8)


@cache
def sessions(setting: str) -> sessionmaker:
    """Sessions for one of the two roles: DATABASE_URL for the API, WORKER_DATABASE_URL for the worker."""
    # hide_parameters keeps emails and customer text out of logged errors.
    engine = create_engine(database_url(setting), pool_pre_ping=True, hide_parameters=True)
    return sessionmaker(engine, expire_on_commit=False)


def SessionLocal(**options) -> Session:
    return sessions("DATABASE_URL")(**options)


@event.listens_for(Session, "after_begin")
def set_organisation(session: Session, transaction, connection) -> None:
    """Tell PostgreSQL which organisation this transaction is for.

    The row-level policies compare every row with app.org_id. The setting ends with the transaction, so it can't leak to
    the next request that uses the same connection. Without it, those tables look empty.
    """
    org_id = session.info.get("org_id")
    if org_id:
        connection.execute(text("SELECT set_config('app.org_id', :org_id, true)"), {"org_id": str(org_id)})


def organisation_session(org_id: UUID) -> Session:
    return SessionLocal(info={"org_id": org_id})


def get_db() -> Iterator[Session]:
    """A session with no organisation: enough for signing in, but customer data stays invisible."""
    with SessionLocal() as db:
        yield db


def problem_with_database(db: Session) -> str | None:
    """Why this database isn't safe to serve from, or None when it is."""
    version = db.scalar(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
    if not version:
        return "The pgvector extension isn't installed. Run the migrations."
    if tuple(int(part) for part in version.split(".")[:2]) < MIN_PGVECTOR:
        # Older versions ignore the iterative scan setting with only a warning, and small organisations lose results.
        return f"pgvector {version} is too old. Version 0.8 or later is needed."
    if db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")):
        return "This database role skips row-level security. Sign in as ekis_api or ekis_worker."
    return None
