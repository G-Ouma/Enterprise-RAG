"""Database tables. Customer data carries org_id, and row-level security in the migrations enforces it."""
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    REAL, BigInteger, CheckConstraint, Computed, DateTime, ForeignKey, ForeignKeyConstraint, Identity, Index, Numeric,
    SmallInteger, Text, UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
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
    password_hash: Mapped[str | None]  # empty until an invited person has used their link
    email_confirmed_at: Mapped[datetime | None]  # when they showed that they read this address's mail
    signed_out_at: Mapped[datetime | None]  # from every device at once: no token from before this counts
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


class Invitation(Base):
    """A link that lets someone choose their password. Only a hash of it is kept, and it works once."""

    __tablename__ = "invitations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "user_id"], ["memberships.org_id", "memberships.user_id"], ondelete="CASCADE"
        ),
        UniqueConstraint("user_id", name="invitations_user_id_key"),
    )

    token_hash: Mapped[str] = mapped_column(primary_key=True)
    org_id: Mapped[UUID]
    user_id: Mapped[UUID]
    expires_at: Mapped[datetime]


class RateLimit(Base):
    """How often something was done since the count last started again. The key is a hash of what and who."""

    __tablename__ = "rate_limits"
    __table_args__ = (Index("rate_limits_resets_at_idx", "resets_at"),)

    key: Mapped[str] = mapped_column(primary_key=True)
    count: Mapped[int]
    resets_at: Mapped[datetime]


class Spending(Base):
    """What an organisation's questions and files cost in a day, by UTC. Stays when a conversation is deleted."""

    __tablename__ = "spending"

    org_id: Mapped[UUID] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))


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


class SavedEmbedding(Base):
    """A finished embedding of a document that is still being processed, so that a later attempt can carry on."""

    __tablename__ = "saved_embeddings"
    __table_args__ = (
        ForeignKeyConstraint(["org_id", "document_id"], ["documents.org_id", "documents.id"], ondelete="CASCADE"),
    )

    org_id: Mapped[UUID]
    document_id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(primary_key=True)  # of the text and the model
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_SIZE))


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="conversations_org_id_id_key"),
        ForeignKeyConstraint(["org_id", "user_id"], ["memberships.org_id", "memberships.user_id"], ondelete="CASCADE"),
        Index("conversations_list_idx", "org_id", "user_id", text("updated_at DESC")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    org_id: Mapped[UUID]
    user_id: Mapped[UUID]
    title: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="messages_role_check"),
        CheckConstraint(
            "answer_status IN ('answered', 'insufficient_evidence', 'failed')", name="messages_answer_status_check"
        ),
        UniqueConstraint("org_id", "id", name="messages_org_id_id_key"),
        ForeignKeyConstraint(
            ["org_id", "conversation_id"], ["conversations.org_id", "conversations.id"], ondelete="CASCADE"
        ),
        Index("messages_thread_idx", "conversation_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    org_id: Mapped[UUID]
    conversation_id: Mapped[UUID]
    role: Mapped[str]
    content: Mapped[str]
    answer_status: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.clock_timestamp())


class Citation(Base):
    __tablename__ = "citations"
    __table_args__ = (
        ForeignKeyConstraint(["org_id", "message_id"], ["messages.org_id", "messages.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "document_id"], ["documents.org_id", "documents.id"], ondelete="SET NULL (document_id)"
        ),
        ForeignKeyConstraint(["org_id", "chunk_id"], ["chunks.org_id", "chunks.id"], ondelete="SET NULL (chunk_id)"),
    )

    message_id: Mapped[UUID] = mapped_column(primary_key=True)
    marker: Mapped[int] = mapped_column(primary_key=True)  # the [1] shown in the answer
    org_id: Mapped[UUID]
    document_id: Mapped[UUID | None]
    chunk_id: Mapped[UUID | None]
    document_name: Mapped[str]
    page_start: Mapped[int | None]
    page_end: Mapped[int | None]
    section_path: Mapped[str | None]


class Feedback(Base):
    """What someone thought of an answer."""

    __tablename__ = "feedback"
    __table_args__ = (
        CheckConstraint("rating IN (-1, 1)", name="feedback_rating_check"),
        ForeignKeyConstraint(["org_id", "message_id"], ["messages.org_id", "messages.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["org_id", "user_id"], ["memberships.org_id", "memberships.user_id"], ondelete="CASCADE"),
    )

    message_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    org_id: Mapped[UUID]
    rating: Mapped[int] = mapped_column(SmallInteger)
    comment: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class QueryRun(Base):
    """One search or question: what was looked for, how long each step took and what it cost."""

    __tablename__ = "query_runs"
    __table_args__ = (
        CheckConstraint("groundedness BETWEEN 0 AND 1", name="query_runs_groundedness_check"),
        UniqueConstraint("org_id", "id", name="query_runs_org_id_id_key"),
        ForeignKeyConstraint(["org_id", "message_id"], ["messages.org_id", "messages.id"], ondelete="CASCADE"),
        Index("query_runs_time_idx", "org_id", text("created_at DESC")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    org_id: Mapped[UUID] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"))
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    message_id: Mapped[UUID | None]  # the answer; empty for a search
    query_text: Mapped[str]
    config: Mapped[dict] = mapped_column(JSONB)
    retrieval_ms: Mapped[int | None]
    rerank_ms: Mapped[int | None]
    generation_ms: Mapped[int | None]
    check_ms: Mapped[int | None]  # comparing the answer with its sources, once it was written
    total_ms: Mapped[int | None]
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    groundedness: Mapped[float | None] = mapped_column(REAL)
    error_code: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class QueryRunChunk(Base):
    __tablename__ = "query_run_chunks"
    __table_args__ = (
        ForeignKeyConstraint(["org_id", "run_id"], ["query_runs.org_id", "query_runs.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["org_id", "chunk_id"], ["chunks.org_id", "chunks.id"], ondelete="SET NULL (chunk_id)"),
        Index("query_run_chunks_run_idx", "run_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    run_id: Mapped[UUID]
    org_id: Mapped[UUID]
    chunk_id: Mapped[UUID | None]
    dense_rank: Mapped[int | None]
    keyword_rank: Mapped[int | None]
    rrf_score: Mapped[float | None] = mapped_column(REAL)
    rerank_score: Mapped[float | None] = mapped_column(REAL)
    in_prompt: Mapped[bool] = mapped_column(server_default=text("false"))


class EmailCode(Base):
    """A code that was sent to someone's email. Only a hash is kept, and a new code replaces the last one."""

    __tablename__ = "email_codes"
    __table_args__ = (CheckConstraint("purpose IN ('reset', 'confirm')", name="email_codes_purpose_check"),)

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    purpose: Mapped[str] = mapped_column(primary_key=True)
    code_hash: Mapped[str]
    tries: Mapped[int] = mapped_column(server_default=text("0"))  # wrong ones
    expires_at: Mapped[datetime]


class EvalRun(Base):
    """Scores of one evaluation, with the code version and settings that produced them. Not customer data."""

    __tablename__ = "eval_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=NEW_ID)
    git_sha: Mapped[str]
    dataset: Mapped[str]  # name and version
    config: Mapped[dict] = mapped_column(JSONB)
    metrics: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ServiceCount(Base):
    """How often a part of the service worked and failed in one hour, for everyone together. Not customer data."""

    __tablename__ = "service_counts"

    part: Mapped[str] = mapped_column(primary_key=True)
    hour: Mapped[datetime] = mapped_column(primary_key=True)
    ok: Mapped[int]
    failed: Mapped[int]
    last_ok_at: Mapped[datetime | None]
    last_failed_at: Mapped[datetime | None]
    last_problem: Mapped[str | None]  # an error code or one of our own sentences, never a customer's text


class WorkerStatus(Base):
    """One row: the last sign of life of any worker. Not customer data."""

    __tablename__ = "worker_status"
    __table_args__ = (CheckConstraint("id = 1", name="worker_status_one_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    seen_at: Mapped[datetime]
    waiting_since: Mapped[datetime | None]  # when the first waiting job could have started; empty if none waits
