"""Settings, read from the environment or a local .env file."""
import os
import re
from decimal import Decimal

from dotenv import load_dotenv

load_dotenv()

APP_NAME = "Knowledge Intelligence"

ACCESS_TOKEN_MINUTES = 15
REFRESH_TOKEN_DAYS = 30
INVITATION_DAYS = 7
CODE_MINUTES = 30  # how long a code sent by email works
CODE_TRIES = 5
MIN_SECRET = 32

# How often something may be done, and within how many seconds
SIGN_INS_PER_EMAIL = (10, 15 * 60)  # that failed
SIGN_INS_PER_ADDRESS = (50, 15 * 60)  # more, because a whole office can share one address
SIGN_UPS_PER_ADDRESS = (10, 60 * 60)
INVITATIONS_PER_ADMIN = (50, 60 * 60)
CODES_PER_EMAIL = (5, 60 * 60)
CODES_PER_ADDRESS = (20, 60 * 60)
CODE_USES_PER_ADDRESS = (50, 15 * 60)
QUESTIONS_PER_MEMBER = (10, 60)
UPLOADS_PER_MEMBER = (100, 60 * 60)

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_PAGES = 500

EMBEDDING_MODEL = "gemini-embedding-2"
EMBEDDING_PRICE = Decimal("0.20")  # US dollars for a million tokens on the paid tier, December 2026
EMBEDDING_SIZE = 1536  # fixed by the chunks table: changing it needs a migration and new embeddings for every file

ANSWER_MODEL = "gemini-3.5-flash-lite"
BACKUP_MODEL = "gemini-3.1-flash-lite"  # answers when the first can't: each model has a free limit of its own
SILENCE_SECONDS = 10  # how long the first may take before the backup is asked instead
# How long each of them may take to check an answer or write out a follow-up question. With 4 seconds, the backup did half
# of the checks on a busy day, and doubted more right answers than the first model does.
QUICK_SECONDS = 8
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


def daily_budget() -> Decimal:
    """What each organisation may use a day, in US dollars at the prices of Gemini's paid tier."""
    value = os.getenv("DAILY_BUDGET_USD", "").strip() or "1"
    if not re.fullmatch(r"\d{1,6}(\.\d{1,6})?", value):
        raise RuntimeError("DAILY_BUDGET_USD must be an amount such as 2.50.")
    return Decimal(value)


def jwt_secret() -> str:
    secret = required("JWT_SECRET")
    if len(secret) < MIN_SECRET:
        raise RuntimeError(f"JWT_SECRET must have at least {MIN_SECRET} characters.")
    return secret
