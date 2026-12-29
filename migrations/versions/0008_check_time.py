"""How long checking an answer took, so that it can be told apart from the wait for the answer itself

Revision ID: 0008
Revises: 0007
"""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE query_runs ADD COLUMN check_ms int")


def downgrade() -> None:
    op.execute("ALTER TABLE query_runs DROP COLUMN check_ms")
