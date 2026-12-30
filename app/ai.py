"""Everything that asks Gemini to do something. The rest of the app only uses the functions and errors here, so another
model can take its place.
"""
import os
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from typing import TypeVar

from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from app import health
from app.config import (
    ANSWER_MODEL, ANSWER_PRICES, BACKUP_MODEL, EMBEDDING_MODEL, EMBEDDING_SIZE, QUICK_SECONDS, SILENCE_SECONDS,
    THINKING, required,
)
from app.logs import log

BATCH = 32
RETRY_CODES = [408, 429, 500, 502, 503, 504]

Shape = TypeVar("Shape", bound=BaseModel)


class AIUnavailable(Exception):
    """Gemini is busy, over its limit or unreachable. The same request may work later."""


class DailyLimitReached(AIUnavailable):
    """Trying again only helps after midnight in California, when Google counts from zero again."""


class AIRefused(Exception):
    """The key, the settings or the request itself is wrong. Trying again won't help."""


@dataclass
class Usage:
    """Which model writes, and what it used."""

    model: str = ANSWER_MODEL
    input_tokens: int = 0
    output_tokens: int = 0  # includes any thinking, which is charged as output

    @property
    def cost(self) -> Decimal:
        input_price, output_price = ANSWER_PRICES[self.model]
        return (self.input_tokens * input_price + self.output_tokens * output_price) / 1_000_000


@cache
def client() -> genai.Client:
    """The API makes it at the start. If the first questions made it at the same moment, each would make one of its own,
    and Google's library closes all but the one that is kept, in the middle of their requests.
    """
    return genai.Client(
        api_key=required("GEMINI_API_KEY"),
        http_options=types.HttpOptions(
            base_url=os.getenv("GEMINI_BASE_URL") or None,
            timeout=60_000,  # milliseconds
            retry_options=types.HttpRetryOptions(attempts=3, http_status_codes=RETRY_CODES),
        ),
    )


def translated(error: Exception) -> Exception:
    """Google's errors as one of ours. Its library lets its HTTP client's own connection errors through."""
    if isinstance(error, errors.APIError):
        if error.code == 429 and "PerDay" in str(error.details):  # part of the name Google gives such a limit
            return DailyLimitReached(f"{error.code} {error.status}, daily limit")
        return (AIUnavailable if error.code in RETRY_CODES else AIRefused)(f"{error.code} {error.status}")
    if type(error).__module__.split(".")[0] in ("httpx", "httpx2", "httpcore"):
        return AIUnavailable(type(error).__name__)
    return error


def failed(part: str, error: Exception) -> Exception:
    """The error as one of ours, counted for the Status page if it's Gemini's."""
    ours = translated(error)
    if isinstance(ours, AIUnavailable | AIRefused):
        health.went_wrong(part, explain(ours))
    return ours


def explain(error: AIUnavailable | AIRefused) -> str:
    if isinstance(error, DailyLimitReached):
        return "Today's limit is used up. It starts again at midnight in California"
    return f"{'It refuses our requests' if isinstance(error, AIRefused) else 'Busy or out of reach'} ({error})"


def check_access() -> None:
    """Asks about the usual model instead of asking it something, which uses up none of the limits."""
    options = types.HttpOptions(timeout=10_000, retry_options=types.HttpRetryOptions(attempts=1))
    try:
        client().models.get(model=ANSWER_MODEL, config=types.GetModelConfig(http_options=options))
    except Exception as error:
        raise translated(error) from error


def embed_documents(texts: list[str], title: str) -> list[list[float]]:
    """One vector for each text. Gemini is told what a text is for with these prefixes, as its guide recommends."""
    return embed([f"title: {title} | text: {text}" for text in texts])


def embed_question(question: str) -> list[float]:
    return embed([f"task: search result | query: {question}"])[0]


def embed(texts: list[str]) -> list[list[float]]:
    try:
        response = client().models.embed_content(
            model=EMBEDDING_MODEL,
            # One Content for each text: bare strings would be blended into a single vector.
            contents=[types.Content(parts=[types.Part(text=text)]) for text in texts],
            config=types.EmbedContentConfig(output_dimensionality=EMBEDDING_SIZE),
        )
    except Exception as error:
        raise failed("gemini_search", error) from error
    health.went_well("gemini_search")
    vectors = [item.values for item in response.embeddings or []]
    if len(vectors) != len(texts) or any(len(vector) != EMBEDDING_SIZE for vector in vectors):
        raise AIRefused("Gemini returned vectors of the wrong number or size")
    return vectors


def write_with_backup(system: str, prompt: str, usage: Usage) -> Iterator[str]:
    """The reply of the usual model, or of the backup if that one can't start. The usage says which one it was."""
    started = False
    try:
        for piece in write(system, prompt, usage, patient=False):
            started = True
            yield piece
        return
    except AIUnavailable as error:
        if started:  # the person has read the beginning, and another model would carry on differently
            raise
        log.warning("using the backup model", extra={"fields": {"reason": str(error)}})
    usage.model, usage.input_tokens, usage.output_tokens = BACKUP_MODEL, 0, 0
    yield from write(system, prompt, usage)


def write(system: str, prompt: str, usage: Usage, patient: bool = True) -> Iterator[str]:
    """The reply of the model named in the usage, piece by piece. Fills in the usage as it goes.

    When not patient, it gives up after the first refusal or a silence of SILENCE_SECONDS.
    """
    finished = None
    options = None if patient else types.HttpOptions(
        timeout=SILENCE_SECONDS * 1000,
        headers={"X-Server-Timeout": "60"},  # otherwise Google would cut off any reply that takes longer in all
        retry_options=types.HttpRetryOptions(attempts=1),
    )
    try:
        for part in client().models.generate_content_stream(
            model=usage.model, contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system, http_options=options,
                thinking_config=types.ThinkingConfig(thinking_level=THINKING),
            ),
        ):
            count(usage, part.usage_metadata)  # each part carries the totals so far
            if part.candidates:
                finished = part.candidates[0].finish_reason or finished
            if part.text:
                yield part.text
    except Exception as error:
        raise failed("gemini_answers", error) from error
    health.went_well("gemini_answers")
    if finished != types.FinishReason.STOP:
        # Cut short, or blocked by Google's filters. Half an answer could mislead, so it doesn't count as one.
        raise AIRefused(f"The reply ended early: {finished.value if finished else 'no reason given'}")


def write_json(
    prompt: str, schema: dict, system: str | None = None, usage: Usage | None = None, patient: bool = True
) -> str:
    """A reply in the given shape. When not patient, it gives up after one refusal or QUICK_SECONDS."""
    usage = usage or Usage()
    options = None if patient else types.HttpOptions(
        timeout=QUICK_SECONDS.get(usage.model, 8) * 1000,
        headers={"X-Server-Timeout": "60"},  # Google refuses a request that gives it less than 10 seconds
        retry_options=types.HttpRetryOptions(attempts=1),
    )
    try:
        response = client().models.generate_content(
            model=usage.model, contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system, response_mime_type="application/json", response_json_schema=schema,
                http_options=options, thinking_config=types.ThinkingConfig(thinking_level=THINKING),
            ),
        )
    except Exception as error:
        raise failed("gemini_answers", error) from error
    health.went_well("gemini_answers")
    count(usage, response.usage_metadata)
    return response.text or ""


def quick_json(prompt: str, shape: type[Shape], system: str, task: str) -> tuple[Shape | None, Usage]:
    """A reply in the given shape, for a person who is waiting. None if neither model manages it in time."""
    for model in (ANSWER_MODEL, BACKUP_MODEL):
        usage = Usage(model)
        try:
            return shape.model_validate_json(write_json(prompt, shape.model_json_schema(), system, usage, False)), usage
        except Exception as error:  # whatever it is, there is always a way to go on without this
            reason = str(error) if isinstance(error, AIUnavailable | AIRefused) else type(error).__name__
            log.warning(f"could not {task}: {reason}", extra={"fields": {"model": model}})
    return None, Usage()


def count(usage: Usage, counts: types.GenerateContentResponseUsageMetadata | None) -> None:
    if counts:
        usage.input_tokens = counts.prompt_token_count or usage.input_tokens
        usage.output_tokens = (
            (counts.candidates_token_count or 0) + (counts.thoughts_token_count or 0) or usage.output_tokens
        )
