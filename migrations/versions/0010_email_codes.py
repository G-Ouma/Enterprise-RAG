"""Codes sent by email, to choose a new password and to confirm a new account's address

Revision ID: 0010
Revises: 0009
"""
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE users ADD email_confirmed_at timestamptz, ADD signed_out_at timestamptz;
        -- Nobody could confirm an address before this, so the accounts that are there already needn't.
        UPDATE users SET email_confirmed_at = now() WHERE password_hash IS NOT NULL;

        CREATE TABLE email_codes (
          user_id     uuid NOT NULL REFERENCES users ON DELETE CASCADE,
          purpose     text NOT NULL CHECK (purpose IN ('reset', 'confirm')),
          code_hash   text NOT NULL,
          tries       int NOT NULL DEFAULT 0,
          expires_at  timestamptz NOT NULL,
          PRIMARY KEY (user_id, purpose)
        );
        GRANT SELECT, INSERT, UPDATE, DELETE ON email_codes TO ekis_api;
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE email_codes;
        ALTER TABLE users DROP COLUMN email_confirmed_at, DROP COLUMN signed_out_at;
    """)
