"""Reading document records. Uploading arrives in milestone 2."""
import base64
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, or_, select

from app.auth import CurrentMember, OrganisationDb
from app.errors import ApiError
from app.models import Document

router = APIRouter(prefix="/documents", tags=["documents"])


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    filename: str
    mime_type: str
    size_bytes: int
    page_count: int | None
    document_date: date | None
    tags: list[str]
    status: str
    created_at: datetime


class DocumentPage(BaseModel):
    items: list[DocumentOut]
    next_cursor: str | None


def make_cursor(document: Document) -> str:
    return base64.urlsafe_b64encode(f"{document.created_at.isoformat()}|{document.id}".encode()).decode()


def read_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        created_at, document_id = base64.urlsafe_b64decode(cursor).decode().split("|")
        moment = datetime.fromisoformat(created_at)
        if moment.tzinfo is None:
            raise ValueError
        return moment, UUID(document_id)
    except ValueError:
        raise ApiError(422, "invalid_field", "cursor: use the next_cursor from the last page.") from None


@router.get("")
def list_documents(
    member: CurrentMember, db: OrganisationDb,
    limit: Annotated[int, Query(ge=1, le=100)] = 20, cursor: str | None = None,
) -> DocumentPage:
    # The database already hides other organisations. Filtering here too lets the query use the index.
    query = select(Document).where(Document.org_id == member.org_id)
    if cursor:
        created_at, document_id = read_cursor(cursor)
        query = query.where(or_(
            Document.created_at < created_at, and_(Document.created_at == created_at, Document.id > document_id)
        ))
    documents = db.scalars(query.order_by(Document.created_at.desc(), Document.id).limit(limit + 1)).all()
    page = documents[:limit]
    return DocumentPage(
        items=[DocumentOut.model_validate(document) for document in page],
        next_cursor=make_cursor(page[-1]) if len(documents) > limit else None,
    )


@router.get("/{document_id}")
def get_document(document_id: UUID, member: CurrentMember, db: OrganisationDb) -> DocumentOut:
    document = db.scalar(select(Document).where(Document.id == document_id, Document.org_id == member.org_id))
    if not document:
        # The same reply whether it doesn't exist or belongs to someone else.
        raise ApiError(404, "not_found", "That document doesn't exist.")
    return DocumentOut.model_validate(document)
