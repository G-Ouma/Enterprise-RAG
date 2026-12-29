"""Counts of what worked and failed, and the worker's sign of life, for the Status page

Revision ID: 0009
Revises: 0008
"""
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE service_counts (
            part text NOT NULL,
            hour timestamptz NOT NULL,
            ok int NOT NULL,
            failed int NOT NULL,
            last_ok_at timestamptz,
            last_failed_at timestamptz,
            last_problem text,
            PRIMARY KEY (part, hour)
        );
        CREATE TABLE worker_status (
            id smallint PRIMARY KEY CONSTRAINT worker_status_one_row CHECK (id = 1),
            seen_at timestamptz NOT NULL,
            waiting_since timestamptz
        );
        GRANT SELECT, INSERT, UPDATE, DELETE ON service_counts TO ekis_api, ekis_worker;
        GRANT SELECT ON worker_status TO ekis_api;
        GRANT SELECT, INSERT, UPDATE ON worker_status TO ekis_worker;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE service_counts, worker_status")
