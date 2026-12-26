"""Organisations, users, sign-in and documents, with row-level security

Revision ID: 0001
Revises:
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE EXTENSION IF NOT EXISTS vector;

        CREATE TABLE organisations (
          id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          name        text NOT NULL,
          created_at  timestamptz NOT NULL DEFAULT now()
        );

        CREATE TABLE users (
          id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          email          text NOT NULL,
          password_hash  text NOT NULL,
          created_at     timestamptz NOT NULL DEFAULT now()
        );
        CREATE UNIQUE INDEX users_email_key ON users (lower(email));

        CREATE TABLE memberships (
          org_id   uuid NOT NULL REFERENCES organisations ON DELETE CASCADE,
          user_id  uuid NOT NULL REFERENCES users ON DELETE CASCADE,
          role     text NOT NULL CHECK (role IN ('admin', 'editor', 'viewer')),
          PRIMARY KEY (org_id, user_id)
        );

        CREATE TABLE refresh_tokens (
          token_hash  text PRIMARY KEY,
          org_id      uuid NOT NULL,
          user_id     uuid NOT NULL,
          expires_at  timestamptz NOT NULL,
          revoked_at  timestamptz,
          FOREIGN KEY (org_id, user_id) REFERENCES memberships ON DELETE CASCADE
        );

        CREATE TABLE documents (
          id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          org_id        uuid NOT NULL REFERENCES organisations ON DELETE CASCADE,
          uploaded_by   uuid REFERENCES users ON DELETE SET NULL,
          filename      text NOT NULL,
          mime_type     text NOT NULL,
          size_bytes    bigint NOT NULL CHECK (size_bytes > 0),
          sha256        text NOT NULL,
          storage_key   text NOT NULL,
          page_count    int,
          document_date date,
          tags          text[] NOT NULL DEFAULT '{}',
          status        text NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
          created_at    timestamptz NOT NULL DEFAULT now(),
          UNIQUE (org_id, id),
          UNIQUE (org_id, sha256)
        );
        CREATE INDEX documents_list_idx ON documents (org_id, created_at DESC, id);
    """)

    # Roles belong to the whole server, so another database on it may have made them already.
    op.execute("""
        DO $$
        BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ekis_api') THEN
            CREATE ROLE ekis_api LOGIN;
          END IF;
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ekis_worker') THEN
            CREATE ROLE ekis_worker LOGIN;
          END IF;
        END $$;

        GRANT USAGE ON SCHEMA public TO ekis_api, ekis_worker;
        GRANT SELECT, INSERT, UPDATE, DELETE
          ON organisations, users, memberships, refresh_tokens, documents TO ekis_api;
        GRANT SELECT, UPDATE ON documents TO ekis_worker;

        ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
        ALTER TABLE documents FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON documents
          USING (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
    """)


def downgrade() -> None:
    # The roles stay: another database on the same server may use them.
    op.execute("DROP TABLE documents, refresh_tokens, memberships, users, organisations")
