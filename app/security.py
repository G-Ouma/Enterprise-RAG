"""Passwords and tokens."""
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt

from app.config import ACCESS_TOKEN_MINUTES, jwt_secret

ALGORITHM = "HS256"


def now() -> datetime:
    return datetime.now(timezone.utc)


def scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${scrypt(password, salt).hex()}"


def password_matches(password: str, saved: str) -> bool:
    salt, digest = saved.split("$")
    return hmac.compare_digest(scrypt(password, bytes.fromhex(salt)), bytes.fromhex(digest))


# Checked when the email is unknown, so a wrong email takes as long as a wrong password.
NOBODY = hash_password(secrets.token_hex(16))


def make_access_token(org_id: UUID, user_id: UUID) -> str:
    issued = now()
    return jwt.encode({
        "sub": str(user_id), "org": str(org_id), "exp": issued + timedelta(minutes=ACCESS_TOKEN_MINUTES),
        "iat": issued.timestamp(),  # with fractions of a second, unlike a datetime here
    }, jwt_secret(), ALGORITHM)


def read_access_token(token: str) -> tuple[UUID, UUID, datetime] | None:
    """The organisation and user in a valid token, and when it was issued. Otherwise None."""
    try:
        claims = jwt.decode(token, jwt_secret(), [ALGORITHM], options={"require": ["sub", "org", "exp", "iat"]})
        return UUID(claims["org"]), UUID(claims["sub"]), datetime.fromtimestamp(claims["iat"], timezone.utc)
    except (jwt.InvalidTokenError, ValueError):
        return None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
