"""Sends emails through Brevo's web API. Many free hosts, Render among them, block the ports that email normally uses.

Without its two settings the app works as before, but nobody can reset a password and new accounts aren't checked.
"""
import os
import re

import httpx

from app import health
from app.config import APP_NAME
from app.logs import log

API = "https://api.brevo.com/v3"
TIMEOUT = 10


class MailUnavailable(Exception):
    """The message never holds an address, because it's logged and shown on the Status page."""


class NotAllowed(MailUnavailable):
    """The key works, but not for this."""


def settings() -> tuple[str, str] | None:
    """The key and the address that emails come from, or None when this site sends no email."""
    key, sender = (os.getenv(name, "").strip() for name in ("BREVO_API_KEY", "EMAIL_FROM"))
    if not key and not sender:
        return None
    if not key or not sender:
        raise RuntimeError("Set both BREVO_API_KEY and EMAIL_FROM, or neither.")
    if not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+", sender):  # never shows the value: a key may have been pasted here
        raise RuntimeError("EMAIL_FROM must be an email address.")
    return key, sender


def is_on() -> bool:
    return settings() is not None


def call(method: str, path: str, **more) -> None:
    key, _ = settings()
    try:
        reply = httpx.request(method, f"{API}/{path}", headers={"api-key": key}, timeout=TIMEOUT, **more)
    except httpx.HTTPError as error:
        raise MailUnavailable("The email service can't be reached") from error
    if reply.status_code == 401:
        raise MailUnavailable("The email service doesn't accept our key")
    if reply.status_code == 403:
        raise NotAllowed("The email service doesn't let our key do this")
    if reply.status_code == 429:
        raise MailUnavailable("The email service says we ask too often")
    if not reply.is_success:
        raise MailUnavailable(f"The email service refuses our requests ({reply.status_code})")


def check_access() -> None:
    try:
        call("GET", "account")
    except NotAllowed:
        pass  # a key that may only send emails is the safer choice


def send(to: str, subject: str, text: str) -> bool:
    """Whether it was handed over. Runs after the reply to the visitor, so a failure can only be logged and counted."""
    _, sender = settings()
    try:
        call("POST", "smtp/email", json={
            "sender": {"name": APP_NAME, "email": sender}, "to": [{"email": to}], "subject": subject, "textContent": text,
        })
    except MailUnavailable as problem:
        log.error("email not sent", extra={"fields": {"reason": str(problem)}})
        health.went_wrong("email", str(problem))
        return False
    health.went_well("email")
    return True
