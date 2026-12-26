"""The API. Run it with: uvicorn app.main:app"""
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI
from sqlalchemy.orm import Session

from app import auth, documents, storage
from app.config import jwt_secret
from app.db import SessionLocal, get_db, problem_with_database
from app.errors import ApiError, add_error_handlers
from app.limits import BodyLimit
from app.logs import RequestLog, log, set_up_logging


@asynccontextmanager
async def lifespan(app: FastAPI):
    set_up_logging()
    jwt_secret()  # stop now if it's missing, not at the first sign-in
    storage.bucket()
    with SessionLocal() as db:
        problem = problem_with_database(db)
    if problem:
        raise RuntimeError(problem)
    log.info("started")
    yield


app = FastAPI(title="Enterprise Knowledge Intelligence System", version="0.2.0", lifespan=lifespan)
app.add_middleware(BodyLimit)
app.add_middleware(RequestLog)  # added last, so it also covers what BodyLimit refuses
add_error_handlers(app)
app.include_router(auth.router, prefix="/v1")
app.include_router(documents.router, prefix="/v1")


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
