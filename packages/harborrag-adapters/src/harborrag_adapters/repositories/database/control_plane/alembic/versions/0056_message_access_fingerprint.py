"""Store the access fingerprint an assistant answer was produced under.

A session's history shows an answer only to a reader whose tenant scope still has the
fingerprint stored with it. Rows written before this revision keep NULL, which reads as
redacted, so nothing is backfilled. The module imports no model and no core code.

Revision ID: 0056
Revises: 0055

Phase: expand
Reversible: yes; the downgrade drops the column and the fingerprints stored in it
Touches: conversation_messages (access_fingerprint); nullable, no backfill
Locks: brief lock on conversation_messages to add or drop a nullable column;
       lock_timeout 5s on Postgres in both directions
Deploy: before the application release
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

_MESSAGES = "conversation_messages"
_FINGERPRINT = "access_fingerprint"
_FINGERPRINT_LENGTH = 64
"""Characters in a SHA-256 hex digest, the form ``AccessScope.fingerprint()`` returns."""


def _bound_lock_wait() -> None:
    """Fail fast on Postgres rather than queue the table's traffic behind the lock."""
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    """Add the nullable fingerprint column."""
    _bound_lock_wait()
    op.add_column(_MESSAGES, sa.Column(_FINGERPRINT, sa.String(_FINGERPRINT_LENGTH), nullable=True))


def downgrade() -> None:
    """Drop the fingerprint column; SQLite copies the table to drop it."""
    _bound_lock_wait()
    with op.batch_alter_table(_MESSAGES) as batch:
        batch.drop_column(_FINGERPRINT)
