"""Short codes sent by email, which show that someone reads the mail of an address.

They are codes and not links, because email services pass links through their own servers to count the clicks.
"""
import hashlib
import hmac
from datetime import timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import mail
from app.config import APP_NAME, CODE_MINUTES, CODE_TRIES, jwt_secret
from app.db import SessionLocal
from app.models import EmailCode, User
from app.security import now, secrets

Purpose = Literal["reset", "confirm"]

LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # without those that look alike, such as O and 0
LENGTH = 8

MESSAGES = {
    "reset": ("Your code to choose a new password", "Use this code to choose a new password"),
    "confirm": ("Your code to confirm your email", "Use this code to confirm your email address"),
}


def code_hash(user_id: UUID, purpose: Purpose, code: str) -> str:
    """A code is short enough to guess from a plain hash, so the key that signs our tokens is mixed in."""
    return hmac.new(jwt_secret().encode(), f"{purpose}\n{user_id}\n{code}".encode(), hashlib.sha256).hexdigest()


def send_code(email: str, purpose: Purpose) -> None:
    """Replaces an earlier code. Run this after replying: how long it takes would tell whether the account exists."""
    with SessionLocal() as db:
        user = db.scalar(select(User).where(func.lower(User.email) == email))
        # Someone who was invited and hasn't joined yet chooses their password with the admin's link.
        if not user or not user.password_hash:
            return
        code = "".join(secrets.choice(LETTERS) for _ in range(LENGTH))
        values = {
            "code_hash": code_hash(user.id, purpose, code), "tries": 0,
            "expires_at": now() + timedelta(minutes=CODE_MINUTES),
        }
        db.execute(
            insert(EmailCode).values(user_id=user.id, purpose=purpose, **values)
            .on_conflict_do_update(index_elements=["user_id", "purpose"], set_=values)
        )
        to = user.email
        db.commit()
    subject, use = MESSAGES[purpose]
    mail.send(to, subject, (
        f"{use} at {APP_NAME}:\n\n{code[:4]}-{code[4:]}\n\nIt works once, for {CODE_MINUTES} minutes.\n\n"
        "If you didn't ask for it, you can ignore this email. Never give the code to anyone."
    ))


def use_code(db: Session, user_id: UUID, purpose: Purpose, code: str) -> bool:
    """Whether the code is right. Commits a wrong try, and otherwise leaves the commit to the caller."""
    saved = db.get(EmailCode, (user_id, purpose), with_for_update=True)
    if not saved or saved.expires_at < now() or saved.tries >= CODE_TRIES:
        return False
    typed = "".join(code.upper().replace("-", "").split())
    if not hmac.compare_digest(saved.code_hash, code_hash(user_id, purpose, typed)):
        saved.tries += 1
        db.commit()
        return False
    db.delete(saved)
    return True
