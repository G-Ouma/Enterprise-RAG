"""Database tables. Customer data carries org_id, and row-level security in the migrations enforces it."""
from datetime import date, datetime
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger, CheckConstraint, Computed, DateTime, ForeignKey, ForeignKeyConstraint, Index, Text, UniqueConstraint,
    func, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import EMBEDDING_SIZE

NEW_ID = text("gen_random_uuid()")


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True), str: Text}


class Organisation(Base):
    __tablename__ = "organisations"

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    name: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    email: Mapped[str]
    password_hash: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


Index("users_email_key", func.lower(User.email), unique=True)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (CheckConstraint("role IN ('admin', 'editor', 'viewer')", name="memberships_role_check"),)

    org_id: Mapped[UUID] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str]


class RefreshToken(Base):
    """Only a hash is kept, so a copy of the database can't be used to sign in."""

    __tablename__ = "refresh_tokens"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "user_id"], ["memberships.org_id", "memberships.user_id"], ondelete="CASCADE"
        ),
    )

    token_hash: Mapped[str] = mapped_column(primary_key=True)
    org_id: Mapped[UUID]
    user_id: Mapped[UUID]
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="documents_size_bytes_check"),
        CheckConstraint("status IN ('queued', 'processing', 'ready', 'failed')", name="documents_status_check"),
        UniqueConstraint("org_id", "id", name="documents_org_id_id_key"),
        UniqueConstraint("org_id", "sha256", name="documents_org_id_sha256_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    org_id: Mapped[UUID] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"))
    uploaded_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    filename: Mapped[str]
    mime_type: Mapped[str]
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str]
    storage_key: Mapped[str]
    page_count: Mapped[int | None]
    document_date: Mapped[date | None]
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    status: Mapped[str] = mapped_column(server_default=text("'queued'"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


Index("documents_list_idx", Document.org_id, Document.created_at.desc(), Document.id)


class IngestionJob(Base):
    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed')", name="ingestion_jobs_status_check"),
        CheckConstraint(
            "stage IN ('extracting', 'chunking', 'embedding', 'storing')", name="ingestion_jobs_stage_check"
        ),
        ForeignKeyConstraint(["org_id", "document_id"], ["documents.org_id", "documents.id"], ondelete="CASCADE"),
        Index(
            "one_active_job_per_document", "document_id", unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index("jobs_queue_idx", "run_after", postgresql_where=text("status = 'queued'")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    org_id: Mapped[UUID]
    document_id: Mapped[UUID]
    status: Mapped[str] = mapped_column(server_default=text("'queued'"))
    stage: Mapped[str | None]
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    error_code: Mapped[str | None]
    run_after: Mapped[datetime] = mapped_column(server_default=func.now())
    locked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="chunks_org_id_id_key"),
        UniqueConstraint("document_id", "chunk_index", name="chunks_document_id_chunk_index_key"),
        ForeignKeyConstraint(["org_id", "document_id"], ["documents.org_id", "documents.id"], ondelete="CASCADE"),
        Index("chunks_org_document_idx", "org_id", "document_id"),
        Index(
            "chunks_embedding_idx", "embedding", postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("chunks_search_idx", "search_vector", postgresql_using="gin"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    org_id: Mapped[UUID]
    document_id: Mapped[UUID]
    chunk_index: Mapped[int]
    content: Mapped[str]
    token_count: Mapped[int]
    page_start: Mapped[int | None]  # PDF only
    page_end: Mapped[int | None]  # PDF only
    section_path: Mapped[str | None]  # Word only, for example "Leave policy > Maternity"
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_SIZE))
    embedding_model: Mapped[str]
    search_vector: Mapped[str | None] = mapped_column(
        TSVECTOR, Computed("to_tsvector('english', content)", persisted=True)
    )
