"""Conversations, citations and the log of questions

Revision ID: 0003
Revises: 0002
"""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TABLES = ("conversations", "messages", "citations", "query_runs", "query_run_chunks")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE conversations (
          id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          org_id      uuid NOT NULL,
          user_id     uuid NOT NULL,
          title       text,
          created_at  timestamptz NOT NULL DEFAULT now(),
          updated_at  timestamptz NOT NULL DEFAULT now(),
          UNIQUE (org_id, id),
          FOREIGN KEY (org_id, user_id) REFERENCES memberships ON DELETE CASCADE
        );
        CREATE INDEX conversations_list_idx ON conversations (org_id, user_id, updated_at DESC);

        CREATE TABLE messages (
          id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          org_id           uuid NOT NULL,
          conversation_id  uuid NOT NULL,
          role             text NOT NULL CHECK (role IN ('user', 'assistant')),
          content          text NOT NULL,
          answer_status    text CHECK (answer_status IN ('answered', 'insufficient_evidence', 'failed')),
          created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
          UNIQUE (org_id, id),
          FOREIGN KEY (org_id, conversation_id) REFERENCES conversations (org_id, id) ON DELETE CASCADE
        );
        CREATE INDEX messages_thread_idx ON messages (conversation_id, created_at);

        -- The name and place are kept but not the quoted text, so deleting a document leaves no passages here.
        CREATE TABLE citations (
          message_id     uuid NOT NULL,
          marker         int NOT NULL,
          org_id         uuid NOT NULL,
          document_id    uuid,
          chunk_id       uuid,
          document_name  text NOT NULL,
          page_start     int,
          page_end       int,
          section_path   text,
          PRIMARY KEY (message_id, marker),
          FOREIGN KEY (org_id, message_id) REFERENCES messages (org_id, id) ON DELETE CASCADE,
          FOREIGN KEY (org_id, document_id) REFERENCES documents (org_id, id) ON DELETE SET NULL (document_id),
          FOREIGN KEY (org_id, chunk_id) REFERENCES chunks (org_id, id) ON DELETE SET NULL (chunk_id)
        );

        CREATE TABLE query_runs (
          id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          org_id              uuid NOT NULL REFERENCES organisations ON DELETE CASCADE,
          user_id             uuid REFERENCES users ON DELETE SET NULL,
          message_id          uuid,
          query_text          text NOT NULL,
          config              jsonb NOT NULL,
          retrieval_ms        int,
          rerank_ms           int,
          generation_ms       int,
          total_ms            int,
          input_tokens        int,
          output_tokens       int,
          cost_usd            numeric(12, 6),
          groundedness        real CHECK (groundedness BETWEEN 0 AND 1),
          error_code          text,
          created_at          timestamptz NOT NULL DEFAULT now(),
          UNIQUE (org_id, id),
          FOREIGN KEY (org_id, message_id) REFERENCES messages (org_id, id) ON DELETE CASCADE
        );
        CREATE INDEX query_runs_time_idx ON query_runs (org_id, created_at DESC);

        CREATE TABLE query_run_chunks (
          id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          run_id        uuid NOT NULL,
          org_id        uuid NOT NULL,
          chunk_id      uuid,
          dense_rank    int,
          keyword_rank  int,
          rrf_score     real,
          rerank_score  real,
          in_prompt     boolean NOT NULL DEFAULT false,
          FOREIGN KEY (org_id, run_id) REFERENCES query_runs (org_id, id) ON DELETE CASCADE,
          FOREIGN KEY (org_id, chunk_id) REFERENCES chunks (org_id, id) ON DELETE SET NULL (chunk_id)
        );
        CREATE INDEX query_run_chunks_run_idx ON query_run_chunks (run_id);
    """)
    for table in TABLES:
        op.execute(f"""
            GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO ekis_api;
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY tenant_isolation ON {table}
              USING (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
        """)


def downgrade() -> None:
    op.execute(f"DROP TABLE {', '.join(TABLES)}")
