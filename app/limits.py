"""How large a request may be, and how often a person may do something."""
import hashlib
import math
import os
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import case, delete, select
from sqlalchemy.dialects.postgresql import insert

from app.config import MAX_FILE_BYTES
from app.db import SessionLocal
from app.errors import ApiError, error_response
from app.models import RateLimit
from app.security import now

MAX_BODY = MAX_FILE_BYTES + 1024 * 1024  # room for the form around the file


class BodyTooLarge(Exception):
    pass


class BodyLimit:
    """Refuses a body that is far too large before it is read, whoever sends it."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        refusal = error_response(413, "file_too_large", f"Files can be up to {MAX_FILE_BYTES // 1024 // 1024} MB.")
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_BODY:
            return await refusal(scope, receive, send)

        received = 0

        async def counted():
            """A body sent in pieces doesn't declare its size, so count it as it arrives."""
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY:
                raise BodyTooLarge  # stops the reading; FastAPI turns it into a 400, which is replaced below
            return message

        async def corrected(message):
            if received <= MAX_BODY:
                await send(message)
            elif message["type"] == "http.response.start":
                await refusal(scope, receive, send)

        await self.app(scope, counted, corrected)


def client_address(request: Request) -> str:
    """Where a request comes from. Behind a proxy, every connection comes from the proxy, so there the host has to say
    which header holds the real address. It must be one that the proxy always sets itself, or anyone could make one up.
    """
    header = os.getenv("CLIENT_ADDRESS_HEADER", "").strip()
    return (header and request.headers.get(header)) or (request.client.host if request.client else "unknown")


ClientAddress = Annotated[str, Depends(client_address)]


def limit(action: str, who: object, allowed: tuple[int, int]) -> None:
    """Count one more, and refuse it if that is too many. The count lives in the database, so it survives a restart and
    holds for several copies of the API together.
    """
    most, seconds = allowed
    moment = now()
    expired = RateLimit.resets_at <= moment
    resets_at = moment + timedelta(seconds=seconds)
    with SessionLocal() as db:
        count, resets_at = db.execute(
            insert(RateLimit).values(key=key_of(action, who), count=1, resets_at=resets_at)
            .on_conflict_do_update(index_elements=[RateLimit.key], set_={
                "count": case((expired, 1), else_=RateLimit.count + 1),
                "resets_at": case((expired, resets_at), else_=RateLimit.resets_at),
            })
            .returning(RateLimit.count, RateLimit.resets_at)
        ).one()
        if count == 1:  # now and then, clear away the counts that have ended
            old = select(RateLimit.key).where(RateLimit.resets_at <= moment).limit(100).with_for_update(skip_locked=True)
            db.execute(delete(RateLimit).where(RateLimit.key.in_(old)))
        db.commit()
    if count > most:
        raise too_many("rate_limited", "That's too many in a short time.", resets_at)


def forget(action: str, who: object) -> None:
    with SessionLocal() as db:
        db.execute(delete(RateLimit).where(RateLimit.key == key_of(action, who)))
        db.commit()


def key_of(action: str, who: object) -> str:
    return hashlib.sha256(f"{action}\n{who}".encode()).hexdigest()


def too_many(code: str, reason: str, until: datetime) -> ApiError:
    seconds = max(1, math.ceil((until - now()).total_seconds()))
    for size, unit in ((3600, "hour"), (60, "minute"), (1, "second")):
        if seconds >= size:
            count = math.ceil(seconds / size)
            wait = f"{count} {unit}{'s' if count > 1 else ''}"
            break
    return ApiError(429, code, f"{reason} Try again in {wait}.", retry_after=seconds)
