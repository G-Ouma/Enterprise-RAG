"""Invitations, counters for the limits, and what each organisation spends a day

Revision ID: 0007
Revises: 0006
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        -- Someone who was invited has no password until they use their link.
        ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL;

        CREATE TABLE invitations (
          token_hash  text PRIMARY KEY,
          org_id      uuid NOT NULL,
          user_id     uuid NOT NULL UNIQUE,
          expires_at  timestamptz NOT NULL,
          FOREIGN KEY (org_id, user_id) REFERENCES memberships ON DELETE CASCADE
        );
        GRANT SELECT, INSERT, UPDATE, DELETE ON invitations TO ekis_api;

        CREATE TABLE rate_limits (
          key        text PRIMARY KEY,
          count      int NOT NULL,
          resets_at  timestamptz NOT NULL
        );
        CREATE INDEX rate_limits_resets_at_idx ON rate_limits (resets_at);
        GRANT SELECT, INSERT, UPDATE, DELETE ON rate_limits TO ekis_api;

        -- Apart from the question log, because deleting a conversation deletes its entries there.
        CREATE TABLE spending (
          org_id    uuid NOT NULL REFERENCES organisations ON DELETE CASCADE,
          day       date NOT NULL,
          cost_usd  numeric(12, 6) NOT NULL,
          PRIMARY KEY (org_id, day)
        );
        GRANT SELECT, INSERT, UPDATE ON spending TO ekis_api, ekis_worker;

        ALTER TABLE spending ENABLE ROW LEVEL SECURITY;
        ALTER TABLE spending FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON spending
          USING (org_id = nullif(current_setting('app.org_id', true), '')::uuid);
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE spending, rate_limits, invitations;
        DELETE FROM users WHERE password_hash IS NULL;
        ALTER TABLE users ALTER COLUMN password_hash SET NOT NULL;
    """)
