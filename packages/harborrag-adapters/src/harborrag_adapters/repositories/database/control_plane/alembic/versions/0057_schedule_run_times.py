"""Add run timestamps to schedules.

Revision ID: 0057
Revises: 0056

Phase: expand
Reversible: yes; downgrade drops the timestamps
Touches: schedules (two nullable columns, no rows rewritten)
Locks: brief exclusive DDL lock, with a five second lock wait on PostgreSQL
Deploy: before the application release
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def _bound_lock_wait() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
        op.execute("SET LOCAL statement_timeout = '30s'")


def upgrade() -> None:
    """Add nullable timestamps without backfilling historical runs."""
    _bound_lock_wait()
    op.add_column("schedules", sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "schedules", sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    """Remove the timestamps while preserving schedules and slots."""
    _bound_lock_wait()
    op.drop_column("schedules", "last_success_at")
    op.drop_column("schedules", "last_run_at")
