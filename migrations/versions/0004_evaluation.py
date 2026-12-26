"""Results of evaluation runs

Revision ID: 0004
Revises: 0003
"""
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Scores on the test documents, not customer data, so it has no organisation and no row-level policy.
    op.execute("""
        CREATE TABLE eval_runs (
          id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          git_sha      text NOT NULL,
          dataset      text NOT NULL,
          config       jsonb NOT NULL,
          metrics      jsonb NOT NULL,
          created_at   timestamptz NOT NULL DEFAULT now()
        );
        GRANT SELECT, INSERT ON eval_runs TO ekis_api;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE eval_runs")
