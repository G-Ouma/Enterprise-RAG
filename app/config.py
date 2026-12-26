"""Settings, read from the environment or a local .env file."""
import os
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
# US dollars per million tokens on the paid tier, December 2026: https://ai.google.dev/gemini-api/docs/pricing
INPUT_PRICE, OUTPUT_PRICE = Decimal("0.30"), Decimal("2.50")
ANSWER_PASSAGES = 8


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Set {name} in the environment or in .env (see .env.example).")
    return value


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
