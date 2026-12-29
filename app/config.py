"""Settings, read from the environment or a local .env file."""
import os
import re
from decimal import Decimal

from dotenv import load_dotenv

load_dotenv()

ACCESS_TOKEN_MINUTES = 15
REFRESH_TOKEN_DAYS = 30
MIN_SECRET = 32

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_PAGES = 500

EMBEDDING_MODEL = "gemini-embedding-2"
EMBEDDING_SIZE = 1536  # fixed by the chunks table: changing it needs a migration and new embeddings for every file

ANSWER_MODEL = "gemini-3.5-flash-lite"
BACKUP_MODEL = "gemini-3.1-flash-lite"  # answers when the first can't: each model has a free limit of its own
SILENCE_SECONDS = 10  # how long the first may take before the backup is asked instead
CHECK_MODEL = ANSWER_MODEL  # compares each answer with its sources; the backup too often takes longer than this:
CHECK_SECONDS = 8
THINKING = "low"  # both models hardly think unless asked, and then mix up suppliers' prices with our own
# Models that can write answers, with what a million tokens in and out cost in US dollars on the paid tier.
# From https://ai.google.dev/gemini-api/docs/pricing, December 2026. 3.8 Flash is half this price until 31 December.
ANSWER_PRICES = {
    ANSWER_MODEL: (Decimal("0.30"), Decimal("2.50")),
    BACKUP_MODEL: (Decimal("0.25"), Decimal("1.50")),
    "gemini-3.8-flash": (Decimal("1.50"), Decimal("7.50")),
}
ANSWER_PASSAGES = 8
SEARCH_MODE = "dense"  # by meaning; "keyword" goes by words, and "hybrid" joins the two


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Set {name} in the environment or in .env (see .env.example).")
    return value


def web_address(name: str) -> str | None:
    """Never shows the value: a key pasted into the wrong setting would end up in the log."""
    value = os.getenv(name, "").strip()
    if value and not re.fullmatch(r"https?://[\w.-]+(:\d+)?(/\S*)?", value):
        raise RuntimeError(f"{name} must be a web address starting with https:// or http://.")
    return value or None


def database_url(name: str) -> str:
    """Hosts such as Neon give postgresql:// addresses; SQLAlchemy needs the driver named too."""
    url = required(name)
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url.removeprefix(prefix)
    return url


def jwt_secret() -> str:
    secret = required("JWT_SECRET")
    if len(secret) < MIN_SECRET:
        raise RuntimeError(f"JWT_SECRET must have at least {MIN_SECRET} characters.")
    return secret
