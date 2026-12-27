"""Embeddings kept while a document is still being processed

Revision ID: 0005
Revises: 0004
"""
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Kept apart from chunks, so a search never sees half a document.
    op.execute("""
        CREATE TABLE saved_embeddings (
          org_id        uuid NOT NULL,
          document_id   uuid NOT NULL,
          fingerprint   text NOT NULL,
          embedding     vector(1536) NOT NULL,
          PRIMARY KEY (document_id, fingerprint),
          FOREIGN KEY (org_id, document_id) REFERENCES documents (org_id, id) ON DELETE CASCADE
        );
        GRANT SELECT, INSERT, DELETE ON saved_embeddings TO ekis_worker;

        ALTER TABLE saved_embeddings ENABLE ROW LEVEL SECURITY;
        ALTER TABLE saved_embeddings FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON saved_embeddings
          USING (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE saved_embeddings")
