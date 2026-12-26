"""Ingestion jobs and chunks

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The two-column foreign keys stop a job or chunk from pointing at another organisation's document.
    op.execute("""
        CREATE TABLE ingestion_jobs (
          id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          org_id        uuid NOT NULL,
          document_id   uuid NOT NULL,
          status        text NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
          stage         text CHECK (stage IN ('extracting', 'chunking', 'embedding', 'storing')),
          attempts      int NOT NULL DEFAULT 0,
          error_code    text,
          run_after     timestamptz NOT NULL DEFAULT now(),
          locked_at     timestamptz,
          created_at    timestamptz NOT NULL DEFAULT now(),
          finished_at   timestamptz,
          FOREIGN KEY (org_id, document_id) REFERENCES documents (org_id, id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX one_active_job_per_document
          ON ingestion_jobs (document_id) WHERE status IN ('queued', 'running');
        CREATE INDEX jobs_queue_idx ON ingestion_jobs (run_after) WHERE status = 'queued';

        CREATE TABLE chunks (
          id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          org_id           uuid NOT NULL,
          document_id      uuid NOT NULL,
          chunk_index      int NOT NULL,
          content          text NOT NULL,
          token_count      int NOT NULL,
          page_start       int,
          page_end         int,
          section_path     text,
          embedding        vector(1536) NOT NULL,
          embedding_model  text NOT NULL,
          search_vector    tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
          UNIQUE (org_id, id),
          UNIQUE (document_id, chunk_index),
          FOREIGN KEY (org_id, document_id) REFERENCES documents (org_id, id) ON DELETE CASCADE
        );
        CREATE INDEX chunks_org_document_idx ON chunks (org_id, document_id);
        CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops);
        CREATE INDEX chunks_search_idx ON chunks USING gin (search_vector);

        GRANT SELECT, INSERT, UPDATE, DELETE ON ingestion_jobs, chunks TO ekis_api;
        GRANT SELECT, UPDATE ON ingestion_jobs TO ekis_worker;
        GRANT SELECT, INSERT, DELETE ON chunks TO ekis_worker;
    """)
    for table in ("ingestion_jobs", "chunks"):
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY tenant_isolation ON {table}
              USING (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
        """)
    # The worker must see every organisation's queue to claim the next job.
    op.execute("CREATE POLICY worker_queue ON ingestion_jobs TO ekis_worker USING (true)")


def downgrade() -> None:
    op.execute("DROP TABLE chunks, ingestion_jobs")
