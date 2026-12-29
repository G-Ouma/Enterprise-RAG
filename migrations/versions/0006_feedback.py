"""What people thought of the answers

Revision ID: 0006
Revises: 0005
"""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE feedback (
          message_id  uuid NOT NULL,
          user_id     uuid NOT NULL,
          org_id      uuid NOT NULL,
          rating      smallint NOT NULL CHECK (rating IN (-1, 1)),
          comment     text,
          created_at  timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (message_id, user_id),
          FOREIGN KEY (org_id, message_id) REFERENCES messages (org_id, id) ON DELETE CASCADE,
          FOREIGN KEY (org_id, user_id) REFERENCES memberships ON DELETE CASCADE
        );
        GRANT SELECT, INSERT, UPDATE, DELETE ON feedback TO ekis_api;

        ALTER TABLE feedback ENABLE ROW LEVEL SECURITY;
        ALTER TABLE feedback FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON feedback
          USING (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE feedback")
