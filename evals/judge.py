"""The four Ragas scores, with one of Google's models as the judge. A model's opinion, so check a sample of them by hand."""
import asyncio
import re
from collections.abc import Callable
from math import isnan
from time import sleep

from google.genai import types
from pydantic import BaseModel, ValidationError
from ragas.embeddings.base import BaseRagasEmbedding
from ragas.llms.base import InstructorBaseRagasLLM
from ragas.metrics.collections import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness

from app import ai
from app.config import BACKUP_MODEL


# Google's open model has a free limit of thousands of requests a day instead of 500, but only 16,000 tokens a minute.
GEMMA = "gemma-4-31b-it"
WAITS = 30


def ask_gemini(prompt: str, response_model: type[BaseModel]) -> str:
    # Another model than the one that wrote the answers, so that it doesn't judge its own work.
    return ai.write_json(prompt, response_model.model_json_schema(), usage=ai.Usage(BACKUP_MODEL))


def ask_gemma(prompt: str, response_model: type[BaseModel]) -> str:
    """It takes no schema, but Ragas describes the shape in the prompt too."""
    for attempt in range(WAITS):
        try:
            reply = ai.client().models.generate_content(
                model=GEMMA, contents=prompt,
                config=types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level="minimal")),
            )
            break
        except Exception as error:
            problem = ai.translated(error)
            # One question takes more tokens than a minute allows, so each request waits by itself.
            if not isinstance(problem, ai.AIUnavailable) or isinstance(problem, ai.DailyLimitReached) or attempt == WAITS - 1:
                raise problem from error
            sleep(20)
    text = reply.text or ""
    return text[text.find("{"):text.rfind("}") + 1]  # without the ```json around it


class Judge(InstructorBaseRagasLLM):
    def __init__(self, ask: Callable[[str, type[BaseModel]], str] = ask_gemini):
        self.ask = ask

    def generate(self, prompt: str, response_model: type[BaseModel]) -> BaseModel:
        try:
            return response_model.model_validate_json(self.ask(prompt, response_model))
        except ValidationError:  # now and then a reply doesn't fit; a second try usually does
            return response_model.model_validate_json(self.ask(prompt, response_model))

    async def agenerate(self, prompt: str, response_model: type[BaseModel]) -> BaseModel:
        return self.generate(prompt, response_model)


class Embeddings(BaseRagasEmbedding):
    def embed_text(self, text: str, **_) -> list[float]:
        return ai.embed_question(text)

    async def aembed_text(self, text: str, **_) -> list[float]:
        return self.embed_text(text)


def score(
    question: str, answer: str, reference: str, passages: list[str], only_faithfulness: bool = False, gemma: bool = False
) -> dict[str, float]:
    judge = Judge(ask_gemma if gemma else ask_gemini)
    answer = re.sub(r"\s*\[\d+\]", "", answer)  # the source numbers mean nothing to the judge

    async def ask_all() -> dict[str, float]:
        results = {"faithfulness": await Faithfulness(llm=judge).ascore(question, answer, passages)}
        if not only_faithfulness:
            results |= {
                "answer_relevancy": await AnswerRelevancy(llm=judge, embeddings=Embeddings()).ascore(question, answer),
                "context_precision": await ContextPrecision(llm=judge).ascore(question, reference, passages),
                "context_recall": await ContextRecall(llm=judge).ascore(question, passages, reference),
            }
        scores = {name: float(result.value) for name, result in results.items()}
        return {name: round(value, 3) for name, value in scores.items() if not isnan(value)}  # nothing to judge

    return asyncio.run(ask_all())
