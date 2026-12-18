"""Add the last run and last success times to schedules.

Revision ID: 0059
Revises: 0058

Phase: expand
Reversible: yes; the downgrade drops both columns and the times stored in them
Touches: schedules (two nullable columns, added without a default, so no rewrite)
Locks: a brief ACCESS EXCLUSIVE lock on schedules while each column is added
Deploy: before the application release
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

_TZDT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("schedules", sa.Column("last_run_at", _TZDT, nullable=True))
    op.add_column("schedules", sa.Column("last_success_at", _TZDT, nullable=True))


def downgrade() -> None:
    op.drop_column("schedules", "last_success_at")
    op.drop_column("schedules", "last_run_at")
