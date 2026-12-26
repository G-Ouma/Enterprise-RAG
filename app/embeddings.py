"""Turn text into vectors with Gemini."""
import os
from functools import cache

from google import genai
from google.genai import errors, types

from app.config import EMBEDDING_MODEL, EMBEDDING_SIZE, required

BATCH = 32
RETRY_CODES = [408, 429, 500, 502, 503, 504]


class EmbeddingUnavailable(Exception):
    """Gemini is busy, over its limit or unreachable. The same request may work later."""


class EmbeddingRefused(Exception):
    """The key or the settings are wrong. Trying again won't help."""


@cache
def client() -> genai.Client:
    return genai.Client(
        api_key=required("GEMINI_API_KEY"),
        http_options=types.HttpOptions(
            base_url=os.getenv("GEMINI_BASE_URL") or None,
            timeout=60_000,  # milliseconds
            retry_options=types.HttpRetryOptions(attempts=3, http_status_codes=RETRY_CODES),
        ),
    )


def embed_documents(texts: list[str], title: str) -> list[list[float]]:
    """One vector for each text. Gemini is told the title and that these are documents, as its guide recommends."""
    try:
        response = client().models.embed_content(
            model=EMBEDDING_MODEL,
            # One Content for each text: bare strings would be blended into a single vector.
            contents=[types.Content(parts=[types.Part(text=f"title: {title} | text: {text}")]) for text in texts],
            config=types.EmbedContentConfig(output_dimensionality=EMBEDDING_SIZE),
        )
    except errors.APIError as error:
        if error.code in RETRY_CODES:
            raise EmbeddingUnavailable from error
        raise EmbeddingRefused(f"{error.code} {error.status}") from error
    except Exception as error:
        # Google's library lets its HTTP client's own connection errors through.
        if type(error).__module__.split(".")[0] in ("httpx", "httpx2", "httpcore"):
            raise EmbeddingUnavailable from error
        raise
    vectors = [item.values for item in response.embeddings or []]
    if len(vectors) != len(texts) or any(len(vector) != EMBEDDING_SIZE for vector in vectors):
        raise EmbeddingRefused("Gemini returned vectors of the wrong number or size")
    return vectors
