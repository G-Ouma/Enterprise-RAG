"""Uploading, following, opening and deleting documents."""
import base64
import hashlib
from datetime import date, datetime
from typing import Annotated
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, Query, Response, UploadFile
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import storage
from app.auth import CurrentMember, Editor, Member, OrganisationDb, no_nul
from app.config import MAX_FILE_BYTES
from app.errors import ApiError
from app.extract import FAILURES, PDF, detect_type
from app.models import Document, IngestionJob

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


Tag = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=50), AfterValidator(no_nul)
]


class UploadOut(BaseModel):
    document_id: UUID
    job_id: UUID | None
    status: str
    duplicate: bool


class JobError(BaseModel):
    code: str
    message: str


class StatusOut(BaseModel):
    document_id: UUID
    status: str
    stage: str | None
    attempts: int
    error: JobError | None


class FileLink(BaseModel):
    url: str
    expires_in: int = storage.LINK_SECONDS


def find_document(db: Session, member: Member, document_id: UUID) -> Document:
    document = db.scalar(select(Document).where(Document.id == document_id, Document.org_id == member.org_id))
    if not document:
        # The same reply whether it doesn't exist or belongs to someone else.
        raise ApiError(404, "not_found", "That document doesn't exist.")
    return document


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


@router.post("/upload", status_code=202, responses={200: {"model": UploadOut, "description": "Already uploaded"}})
def upload_document(
    member: Editor, db: OrganisationDb, response: Response,
    file: Annotated[UploadFile, File()],
    document_date: Annotated[date | None, Form()] = None,
    tags: Annotated[list[Tag], Form(), Field(max_length=20)] = [],
) -> UploadOut:
    content = file.file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise ApiError(413, "file_too_large", f"Files can be up to {MAX_FILE_BYTES // 1024 // 1024} MB.")
    # Some browsers send a whole path. Keep the name alone.
    filename = (file.filename or "").replace("\\", "/").split("/")[-1].replace("\0", "").strip()[-255:]
    mime_type = detect_type(filename, content)
    if not mime_type:
        raise ApiError(415, "unsupported_file", "Upload a PDF or a Word (.docx) file.")

    sha256 = hashlib.sha256(content).hexdigest()
    same_file = select(Document).where(Document.org_id == member.org_id, Document.sha256 == sha256)
    existing = db.scalar(same_file)
    if not existing:
        document_id = uuid4()
        key = storage.key_for(member.org_id, document_id)
        db.commit()  # don't hold a connection while the file is sent
        storage.save(key, content, mime_type)
        job = IngestionJob(id=uuid4(), org_id=member.org_id, document_id=document_id)
        try:
            db.add(Document(
                id=document_id, org_id=member.org_id, uploaded_by=member.user_id, filename=filename,
                mime_type=mime_type, size_bytes=len(content), sha256=sha256, storage_key=key,
                document_date=document_date, tags=sorted(set(tags)),
            ))
            db.flush()
            db.add(job)
            db.commit()
            return UploadOut(document_id=document_id, job_id=job.id, status="queued", duplicate=False)
        except Exception as error:
            db.rollback()
            storage.delete(key)
            # Someone may have uploaded the same file a moment earlier.
            existing = db.scalar(same_file) if isinstance(error, IntegrityError) else None
            if not existing:
                raise
    response.status_code = 200
    return UploadOut(document_id=existing.id, job_id=None, status=existing.status, duplicate=True)


@router.get("/{document_id}")
def get_document(document_id: UUID, member: CurrentMember, db: OrganisationDb) -> DocumentOut:
    return DocumentOut.model_validate(find_document(db, member, document_id))


@router.get("/{document_id}/status")
def get_status(document_id: UUID, member: CurrentMember, db: OrganisationDb) -> StatusOut:
    document = find_document(db, member, document_id)
    job = db.scalar(
        select(IngestionJob)
        .where(IngestionJob.org_id == member.org_id, IngestionJob.document_id == document_id)
        .order_by(IngestionJob.created_at.desc())
        .limit(1)
    )
    code = job.error_code if job else None
    return StatusOut(
        document_id=document.id, status=document.status, stage=job.stage if job else None,
        attempts=job.attempts if job else 0,
        error=JobError(code=code, message=FAILURES.get(code, FAILURES["internal_error"])) if code else None,
    )


@router.get("/{document_id}/file")
def get_file(document_id: UUID, member: CurrentMember, db: OrganisationDb) -> FileLink:
    document = find_document(db, member, document_id)
    show = "inline" if document.mime_type == PDF else "attachment"
    disposition = f"{show}; filename*=UTF-8''{quote(document.filename)}"
    return FileLink(url=storage.make_link(document.storage_key, disposition))


@router.post("/{document_id}/reprocess", status_code=202)
def reprocess_document(document_id: UUID, member: Editor, db: OrganisationDb) -> UploadOut:
    document = find_document(db, member, document_id)
    job = IngestionJob(org_id=member.org_id, document_id=document_id)
    db.add(job)
    try:
        db.flush()
    except IntegrityError:
        raise ApiError(409, "already_processing", "This document is already being processed.") from None
    document.status = "queued"
    db.commit()
    return UploadOut(document_id=document_id, job_id=job.id, status="queued", duplicate=False)


@router.delete("/{document_id}", status_code=204)
def delete_document(document_id: UUID, member: Editor, db: OrganisationDb) -> None:
    document = find_document(db, member, document_id)
    # The file goes first. If storage is down, the record stays and the person can try again, so no file is left behind.
    storage.delete(document.storage_key)
    db.delete(document)
    db.commit()
