"""Name the slot that waits for a schedule's connection, and the runs a schedule counted.

``queued_due_at`` holds the due time of the slot behind ``queued_at``, so only that slot
gives its place back. ``counted_runs`` lists the last runs counted toward the auto-pause,
so a repeated count changes nothing. Both start empty and nothing is backfilled.

Revision ID: 0057
Revises: 0056

Phase: expand
Reversible: yes; the downgrade drops both columns, and a run counted before it may count again
Touches: schedules (queued_due_at, counted_runs); nullable, no backfill
Locks: brief lock on schedules to add or drop two nullable columns;
       lock_timeout 5s on Postgres in both directions
Deploy: before the application release
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

_SCHEDULES = "schedules"
_WAITING_SLOT = "queued_due_at"
_COUNTED_RUNS = "counted_runs"


def _bound_lock_wait() -> None:
    """Fail fast on Postgres rather than queue the table's traffic behind the lock."""
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    """Add both nullable columns."""
    _bound_lock_wait()
    op.add_column(_SCHEDULES, sa.Column(_WAITING_SLOT, sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        _SCHEDULES,
        sa.Column(_COUNTED_RUNS, sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
    )


def downgrade() -> None:
    """Drop both columns in place: a table copy on SQLite would lose the timetable check."""
    _bound_lock_wait()
    op.drop_column(_SCHEDULES, _COUNTED_RUNS)
    op.drop_column(_SCHEDULES, _WAITING_SLOT)
