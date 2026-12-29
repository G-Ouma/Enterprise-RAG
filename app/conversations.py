"""A person's earlier questions and answers, and what they thought of them. Nobody else can see these."""
from collections import defaultdict
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth import CurrentMember, Member, OrganisationDb, no_nul
from app.errors import ApiError
from app.models import Chunk, Citation, Conversation, Feedback, Message, QueryRun
from app.paging import after, make_cursor

router = APIRouter(tags=["conversations"])

Rating = Literal[-1, 1]


class CitationOut(BaseModel):
    marker: int
    document_id: UUID | None  # null once the document has been deleted
    document_name: str
    page_start: int | None
    page_end: int | None
    section_path: str | None
    passage: str | None  # what the model read, so a person can check it without opening the file; null once it's gone


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str | None
    created_at: datetime
    updated_at: datetime


class ConversationPage(BaseModel):
    items: list[ConversationOut]
    next_cursor: str | None


class MessageOut(BaseModel):
    id: UUID
    role: str
    content: str
    created_at: datetime
    status: str | None  # of an answer
    citations: list[CitationOut]
    groundedness: float | None
    understood_as: str | None  # the follow-up question written out in full, if that was needed
    rating: Rating | None


class ConversationDetail(ConversationOut):
    messages: list[MessageOut]


def own_conversation(db: Session, member: Member, conversation_id: UUID, lock: bool = False) -> Conversation:
    # The database hides other organisations, but not colleagues.
    query = select(Conversation).where(
        Conversation.id == conversation_id, Conversation.org_id == member.org_id, Conversation.user_id == member.user_id
    )
    conversation = db.scalar(query.with_for_update() if lock else query)
    if not conversation:
        raise ApiError(404, "not_found", "That conversation doesn't exist.")
    return conversation


def messages_of(db: Session, conversation_id: UUID, last: int | None = None) -> list[Message]:
    newest_first = (
        select(Message).where(Message.conversation_id == conversation_id).order_by(Message.created_at.desc()).limit(last)
    )
    return list(reversed(db.scalars(newest_first).all()))


@router.get("/conversations")
def list_conversations(
    member: CurrentMember, db: OrganisationDb,
    limit: Annotated[int, Query(ge=1, le=100)] = 20, cursor: str | None = None,
) -> ConversationPage:
    """Your own conversations, the last used first."""
    query = select(Conversation).where(Conversation.org_id == member.org_id, Conversation.user_id == member.user_id)
    if cursor:
        query = query.where(after(cursor, Conversation.updated_at, Conversation.id))
    found = db.scalars(query.order_by(Conversation.updated_at.desc(), Conversation.id).limit(limit + 1)).all()
    page = found[:limit]
    return ConversationPage(
        items=[ConversationOut.model_validate(conversation) for conversation in page],
        next_cursor=make_cursor(page[-1].updated_at, page[-1].id) if len(found) > limit else None,
    )


@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: UUID, member: CurrentMember, db: OrganisationDb) -> ConversationDetail:
    conversation = own_conversation(db, member, conversation_id)
    messages = messages_of(db, conversation_id)
    ids = [message.id for message in messages]
    citations = defaultdict(list)
    for citation, passage in db.execute(
        select(Citation, Chunk.content).outerjoin(Chunk, Chunk.id == Citation.chunk_id)
        .where(Citation.message_id.in_(ids)).order_by(Citation.marker)
    ):
        citations[citation.message_id].append(CitationOut(
            marker=citation.marker, document_id=citation.document_id, document_name=citation.document_name,
            page_start=citation.page_start, page_end=citation.page_end, section_path=citation.section_path,
            passage=passage,
        ))
    runs = {run.message_id: run for run in db.scalars(select(QueryRun).where(QueryRun.message_id.in_(ids)))}
    ratings = dict(db.execute(
        select(Feedback.message_id, Feedback.rating)
        .where(Feedback.message_id.in_(ids), Feedback.user_id == member.user_id)
    ).all())
    return ConversationDetail(
        **ConversationOut.model_validate(conversation).model_dump(),
        messages=[
            MessageOut(
                id=message.id, role=message.role, content=message.content, created_at=message.created_at,
                status=message.answer_status, citations=citations[message.id], rating=ratings.get(message.id),
                groundedness=run.groundedness if (run := runs.get(message.id)) else None,
                understood_as=run.config.get("understood_as") if run else None,
            )
            for message in messages
        ],
    )


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: UUID, member: CurrentMember, db: OrganisationDb) -> Response:
    """Also deletes its questions from the question log, and the ratings of its answers."""
    own_conversation(db, member, conversation_id)
    db.execute(delete(Conversation).where(Conversation.id == conversation_id))
    db.commit()
    return Response(status_code=204)


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: UUID
    rating: Rating = Field(description="1 if the answer helped, -1 if it didn't")
    comment: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=2000), AfterValidator(no_nul)
    ] | None = None


class FeedbackOut(BaseModel):
    message_id: UUID
    rating: Rating
    comment: str | None


@router.post("/feedback")
def rate(body: FeedbackRequest, member: CurrentMember, db: OrganisationDb) -> FeedbackOut:
    """Rate an answer you got. Rating it again replaces what you said before."""
    answer = db.scalar(
        select(Message.id).join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Message.id == body.message_id, Message.role == "assistant",
            Conversation.org_id == member.org_id, Conversation.user_id == member.user_id,
        )
    )
    if not answer:
        raise ApiError(404, "not_found", "That answer doesn't exist.")
    said = {"rating": body.rating, "comment": body.comment or None}
    db.execute(
        insert(Feedback).values(message_id=answer, user_id=member.user_id, org_id=member.org_id, **said)
        .on_conflict_do_update(index_elements=["message_id", "user_id"], set_={**said, "created_at": func.now()})
    )
    db.commit()
    return FeedbackOut(message_id=answer, **said)
