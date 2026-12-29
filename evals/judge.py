"""The four Ragas scores, with Gemini as the judge. A model's opinion, so check a sample of them by hand."""
import asyncio
import re
from math import isnan

from pydantic import BaseModel, ValidationError
from ragas.embeddings.base import BaseRagasEmbedding
from ragas.llms.base import InstructorBaseRagasLLM
from ragas.metrics.collections import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness

from app import ai


class Judge(InstructorBaseRagasLLM):
    def generate(self, prompt: str, response_model: type[BaseModel]) -> BaseModel:
        try:
            return response_model.model_validate_json(ai.write_json(prompt, response_model.model_json_schema()))
        except ValidationError:  # now and then a reply doesn't fit; a second try usually does
            return response_model.model_validate_json(ai.write_json(prompt, response_model.model_json_schema()))

    async def agenerate(self, prompt: str, response_model: type[BaseModel]) -> BaseModel:
        return self.generate(prompt, response_model)


class Embeddings(BaseRagasEmbedding):
    def embed_text(self, text: str, **_) -> list[float]:
        return ai.embed_question(text)

    async def aembed_text(self, text: str, **_) -> list[float]:
        return self.embed_text(text)


def score(
    question: str, answer: str, reference: str, passages: list[str], only_faithfulness: bool = False
) -> dict[str, float]:
    judge = Judge()
    answer = re.sub(r"\s*\[\d+\]", "", answer)  # the source numbers mean nothing to the judge

    async def ask() -> dict[str, float]:
        results = {"faithfulness": await Faithfulness(llm=judge).ascore(question, answer, passages)}
        if not only_faithfulness:
            results |= {
                "answer_relevancy": await AnswerRelevancy(llm=judge, embeddings=Embeddings()).ascore(question, answer),
                "context_precision": await ContextPrecision(llm=judge).ascore(question, reference, passages),
                "context_recall": await ContextRecall(llm=judge).ascore(question, passages, reference),
            }
        scores = {name: float(result.value) for name, result in results.items()}
        return {name: round(value, 3) for name, value in scores.items() if not isnan(value)}  # nothing to judge

    return asyncio.run(ask())
