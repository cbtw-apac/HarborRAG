"""Add the last run and last success times to schedules.

Revision ID: 0059
Revises: 0058

Phase: expand
Reversible: yes; the downgrade drops both columns and the times stored in them
Touches: schedules (last_run_at, last_success_at); nullable, no backfill
Locks: brief lock on schedules to add or drop two nullable columns;
       lock_timeout 5s on Postgres in both directions
Deploy: before the application release
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

_SCHEDULES = "schedules"
_LAST_RUN = "last_run_at"
_LAST_SUCCESS = "last_success_at"


def _bound_lock_wait() -> None:
    """Fail fast on Postgres rather than queue the table's traffic behind the lock."""
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    """Add both nullable columns."""
    _bound_lock_wait()
    op.add_column(_SCHEDULES, sa.Column(_LAST_RUN, sa.DateTime(timezone=True), nullable=True))
    op.add_column(_SCHEDULES, sa.Column(_LAST_SUCCESS, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Drop both columns in place: a table copy on SQLite would lose the timetable check."""
    _bound_lock_wait()
    op.drop_column(_SCHEDULES, _LAST_SUCCESS)
    op.drop_column(_SCHEDULES, _LAST_RUN)
