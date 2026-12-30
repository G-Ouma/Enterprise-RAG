"""Answer a question from the organisation's documents, with a numbered citation behind each statement."""
import json
import time
from collections.abc import Iterator
from uuid import UUID, uuid4

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app import ai
from app.auth import Member
from app.config import ANSWER_MODEL, ANSWER_PASSAGES, EMBEDDING_MODEL, SEARCH_MODE
from app.conversations import CitationOut, own_conversation
from app.db import organisation_session
from app.errors import AI_REFUSED, AI_UNAVAILABLE, ApiError
from app.follow_ups import FollowUp, understand
from app.grounding import (
    NO_ANSWER, ONLY_MATERIAL, SAME_THING, Check, check_markers, check_statements, list_sources,
)
from app.logs import log
from app.models import Chunk, Citation, Conversation, Document, Message, QueryRun
from app.search import EVERYTHING, Filters, Passage, Question, find, log_run, milliseconds_since, still_there
from app.spending import Asker, add_spending

router = APIRouter(tags=["questions"])

PROMPT_VERSION = 3  # raise it with every change to the prompt, so the log shows which one wrote an answer
SYSTEM = f"""You answer questions for staff, using only the sources from their organisation's documents.

- Give a short, direct answer in the language of the question, as plain text without Markdown.
- After each statement, put the number of the source that supports it in square brackets, like [2] or [1][3]. \
An answer without source numbers is thrown away.
- Use nothing you know from elsewhere. A source on a similar topic is not an answer: it must be about the same company, \
person, product and time as the question. {SAME_THING}
- A question can ask for several things. If the sources cover only some of them, answer those and say what is missing. \
That is more useful than no answer.
- If the question is broad and the sources cover its subject without settling it, say so and give what they do say.
- If sources differ because one is newer, the newest is what holds now. Use an older one only when asked about its time.
- If they disagree for any other reason, give both and say which document says what.
- If the sources answer no part of the question, reply with exactly {NO_ANSWER} and nothing else. Never explain that \
the sources don't mention it. {NO_ANSWER} says so.

{ONLY_MATERIAL}"""

CONFIG = {
    "mode": SEARCH_MODE, "embedding_model": EMBEDDING_MODEL, "answer_model": ANSWER_MODEL, "top_k": ANSWER_PASSAGES,
    "prompt_version": PROMPT_VERSION,
}

NOT_COVERED = "Your documents don't answer this question."
NOT_BACKED_UP = "I couldn't back up an answer with your documents, so I'm not giving one."
NOTHING_TO_SEARCH = "There are no documents ready to search yet. Upload one, or wait until it has been read."
NOTHING_CHOSEN = "None of your documents that are ready match what you chose. Choose others, or search all of them."


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: Question
    conversation_id: UUID | None = None  # to ask on in one of your conversations; null starts a new one
    filters: Filters = EVERYTHING
    stream: bool = True
    wait_for_check: bool = False  # sends no pieces, so the answer only arrives once it has been checked


class ChatOut(BaseModel):
    conversation_id: UUID
    message_id: UUID
    query_run_id: UUID
    understood_as: str | None  # a follow-up question, written out in full for the search; null if that wasn't needed
    status: str
    answer: str
    citations: list[CitationOut]
    groundedness: float | None  # 1 if the check found nothing wrong, lower with each problem; null if it wasn't checked
    unsupported: list[str]  # statements that the cited passages don't support, in the checker's words
    left_out: list[str]  # a passage that says something else, or a part of the question that the answer passes over


@router.post("/chat", response_model=ChatOut, responses={200: {
    "description": "A stream of events (start, token, citations, then done or error), or JSON when stream is false",
    "content": {"text/event-stream": {}},
}})
def chat(body: ChatRequest, member: Asker):
    # Searching first means that a problem there is still an ordinary error, not one inside a stream.
    started = time.perf_counter()
    follow_up, question = None, body.question
    if body.conversation_id:
        follow_up = understand(member, body.conversation_id, question)
        question = follow_up.question
    passages, retrieval_ms = find(member, question, ANSWER_PASSAGES, filters=body.filters)
    answer = Answer(
        member, question, passages, started, retrieval_ms, filters=body.filters, follow_up=follow_up,
        wait_for_check=body.wait_for_check,
    )
    events = answer.events()
    if body.stream:
        return StreamingResponse(
            (f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events),
            media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    reply = {}
    for name, data in events:
        if name == "error":
            raise ApiError(503, data["code"], data["message"])
        if name != "token":
            reply |= data
    return ChatOut(**reply)


class Answer:
    def __init__(
        self, member: Member, question: str, passages: list[Passage], started: float, retrieval_ms: int,
        model: str | None = None, filters: Filters = EVERYTHING, follow_up: FollowUp | None = None,
        wait_for_check: bool = False,
    ):
        self.member, self.question, self.passages, self.started = member, question, passages, started
        # Without a named model, the backup steps in when the usual one is unavailable.
        self.write = ai.write if model else ai.write_with_backup
        self.usage = ai.Usage(model or ANSWER_MODEL)
        self.wait_for_check = wait_for_check
        self.failure: ai.AIUnavailable | None = None
        self.follow_up = follow_up
        self.asked = follow_up.asked if follow_up else question  # in the person's own words
        self.understood_as = question if question != self.asked else None
        self.run = QueryRun(
            id=uuid4(), org_id=member.org_id, user_id=member.user_id, query_text=self.asked, retrieval_ms=retrieval_ms,
            config={
                **CONFIG, "filters": filters.used(), "understood_as": self.understood_as, "wait_for_check": wait_for_check,
            },
        )
        self.conversation_id, self.message_id = follow_up.conversation_id if follow_up else uuid4(), uuid4()

    def events(self) -> Iterator[tuple[str, dict]]:
        yield "start", {
            "conversation_id": str(self.conversation_id), "message_id": str(self.message_id),
            "query_run_id": str(self.run.id), "understood_as": self.understood_as,
        }
        if not self.passages:
            yield from self.finish(
                "insufficient_evidence", NOTHING_CHOSEN if self.run.config["filters"] else NOTHING_TO_SEARCH
            )
            return

        written = ""
        writing_since = time.perf_counter()
        error = None
        try:
            for piece in hold_back_no_answer(self.write(SYSTEM, make_prompt(self.question, self.passages), self.usage)):
                written += piece
                if not self.wait_for_check:
                    yield "token", {"text": piece}
        except ai.AIUnavailable as unavailable:
            self.failure = unavailable
            error = AI_UNAVAILABLE
        except ai.AIRefused as refused:
            log.error("gemini refused", extra={"fields": {"reason": str(refused)}})
            error = AI_REFUSED
        except GeneratorExit:  # the person closed the page
            self.run.error_code = "cancelled"
            self.save("failed", "", {})
            raise
        except Exception:
            log.exception("could not write an answer")
            error = ("internal_error", "Something went wrong on our side.")
        finally:
            self.run.generation_ms = milliseconds_since(writing_since)

        if error:
            code, message = error
            self.run.error_code = code
            self.save("failed", "", {})
            yield "error", {"code": code, "message": message}
        elif not written.strip() or NO_ANSWER in written:  # some models explain first and add the code word after
            yield from self.finish("insufficient_evidence", NOT_COVERED)
        else:
            answer, cited = check_markers(written.strip(), self.passages)
            if cited:
                yield from self.finish("answered", answer, cited)
            else:
                yield from self.finish("insufficient_evidence", NOT_BACKED_UP)

    def finish(self, status: str, answer: str, cited: dict[int, Passage] = {}) -> Iterator[tuple[str, dict]]:
        check = Check()
        try:
            yield "citations", {"citations": [
                CitationOut(marker=marker, passage=passage.content, **place(passage)).model_dump(mode="json")
                for marker, passage in cited.items()
            ]}
            if cited:
                checking_since = time.perf_counter()
                try:
                    check = check_statements(self.question, answer, cited, self.passages)
                finally:
                    self.run.check_ms = milliseconds_since(checking_since)
                if check.is_a_refusal:  # so it's shown and counted like any other
                    status, answer, cited = "insufficient_evidence", NOT_COVERED, {}
                    yield "citations", {"citations": []}
        finally:  # also when the person closes the page while the answer is being checked
            self.save(status, answer, cited, check)
        # The answer can differ from the pieces already sent, so it's repeated in full.
        yield "done", {
            "status": status, "answer": answer, "groundedness": check.groundedness, "unsupported": check.unsupported,
            "left_out": check.left_out,
        }

    def save(self, status: str, answer: str, cited: dict[int, Passage], check: Check = Check()) -> None:
        org_id = self.member.org_id
        self.run.total_ms = milliseconds_since(self.started)
        used = [self.usage, check.usage, *([self.follow_up.usage] if self.follow_up else [])]
        self.run.input_tokens = sum(usage.input_tokens for usage in used)
        self.run.output_tokens = sum(usage.output_tokens for usage in used)
        self.run.cost_usd = sum(usage.cost for usage in used)
        self.run.groundedness = check.groundedness
        self.run.config = {**self.run.config, "answer_model": self.usage.model, "check_model": check.usage.model}
        with organisation_session(org_id) as db:
            add_spending(db, org_id, self.run.cost_usd)
            db.commit()  # it was spent, even if the rest can't be kept
            if self.follow_up:
                try:
                    own_conversation(db, self.member, self.conversation_id, lock=True).updated_at = func.now()
                except ApiError:  # deleted while the answer was written, so nothing of it should be kept
                    return
            else:
                db.add(Conversation(
                    id=self.conversation_id, org_id=org_id, user_id=self.member.user_id, title=self.asked[:80]
                ))
            try:
                db.flush()
            except IntegrityError:  # removed from the organisation while the answer was written
                return
            db.add(Message(org_id=org_id, conversation_id=self.conversation_id, role="user", content=self.asked))
            db.flush()
            db.add(Message(
                id=self.message_id, org_id=org_id, conversation_id=self.conversation_id, role="assistant",
                content=answer, answer_status=status,
            ))
            db.flush()
            self.run.message_id = self.message_id
            documents = still_there(db, Document, {passage.document_id for passage in cited.values()})
            chunks = still_there(db, Chunk, {passage.chunk_id for passage in cited.values()})
            for marker, passage in cited.items():
                citation = Citation(
                    message_id=self.message_id, marker=marker, org_id=org_id, chunk_id=passage.chunk_id, **place(passage)
                )
                if passage.document_id not in documents:
                    citation.document_id = None
                if passage.chunk_id not in chunks:
                    citation.chunk_id = None
                db.add(citation)
            log_run(db, self.run, self.passages, in_prompt=True)
            db.commit()


def place(passage: Passage) -> dict:
    return {
        "document_id": passage.document_id, "document_name": passage.document_name,
        "page_start": passage.page_start, "page_end": passage.page_end, "section_path": passage.section_path,
    }


def make_prompt(question: str, passages: list[Passage]) -> str:
    # Said again after the sources, because a model gives the most weight to what it read last.
    return (
        f"{list_sources(dict(enumerate(passages, start=1)))}\n\n{ONLY_MATERIAL}\n\n"
        f"Answer this question from the facts in the sources:\n<question>{question}</question>"
    )


def hold_back_no_answer(pieces: Iterator[str]) -> Iterator[str]:
    """Pass the text on, but nothing at all if it says NO_ANSWER, so the person never sees the code word."""
    start, decided = "", False
    for piece in pieces:
        if decided:
            yield piece
            continue
        start = (start + piece).lstrip()
        if start.startswith(NO_ANSWER):
            for _ in pieces:  # read to the end, so the tokens are counted
                pass
            return
        if not NO_ANSWER.startswith(start):
            decided = True
            yield start
    if not decided and start:
        yield start
