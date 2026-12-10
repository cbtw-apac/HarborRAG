"""Add run timestamps to schedules.

Revision ID: 0052
Revises: 0051

Phase: expand
Reversible: yes; downgrade drops the timestamps
Touches: schedules
Deploy: before the application release
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("schedules", sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "schedules", sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("schedules", "last_success_at")
    op.drop_column("schedules", "last_run_at")
