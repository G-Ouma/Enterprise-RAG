"""The API. Run it with: uvicorn app.main:app"""
import os
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from app import ai, auth, chat, conversations, documents, health, mail, members, search, status, storage, usage, worker
from app.config import daily_budget, jwt_secret
from app.db import SessionLocal, get_db, problem_with_database
from app.errors import ApiError, add_error_handlers
from app.limits import BodyLimit
from app.logs import RequestLog, log, set_up_logging


@asynccontextmanager
async def lifespan(app: FastAPI):
    set_up_logging()
    jwt_secret()  # stop now if it's missing, not at the first sign-in
    daily_budget()
    storage.check_settings()
    mail.settings()
    ai.client()
    with SessionLocal() as db:
        problem = problem_with_database(db)
    if problem:
        raise RuntimeError(problem)
    log.info("started")
    working = worker.in_background() if os.getenv("RUN_WORKER") == "true" else nullcontext()
    with health.writing_counts(SessionLocal), working:
        yield


app = FastAPI(title="Enterprise Knowledge Intelligence System", version="0.3.0", lifespan=lifespan)
app.add_middleware(BodyLimit)
app.add_middleware(RequestLog)  # added last, so it also covers what BodyLimit refuses
add_error_handlers(app)
app.include_router(auth.router, prefix="/v1")
app.include_router(members.router, prefix="/v1")
app.include_router(documents.router, prefix="/v1")
app.include_router(search.router, prefix="/v1")
app.include_router(chat.router, prefix="/v1")
app.include_router(conversations.router, prefix="/v1")
app.include_router(usage.router, prefix="/v1")
app.include_router(status.router, prefix="/v1")
app.include_router(status.public)

WEB = Path(__file__).parent / "web"
app.mount("/web", StaticFiles(directory=WEB), name="web")


@app.get("/", include_in_schema=False)
def page() -> FileResponse:
    # Only our own scripts may run, so text from someone's document can't.
    return FileResponse(WEB / "index.html", headers={
        "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache",
    })


@app.get("/healthz", tags=["health"])
def healthz() -> dict[str, str]:
    """The process is running."""
    return {"status": "ok"}


@app.get("/readyz", tags=["health"])
def readyz(db: Annotated[Session, Depends(get_db)]) -> dict[str, str]:
    """The database and pgvector version are usable."""
    problem = problem_with_database(db)
    if problem:
        raise ApiError(503, "not_ready", problem)
    return {"status": "ready"}
