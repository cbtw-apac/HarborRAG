"""Migration 0056 adds a nullable answer fingerprint column and drops it on downgrade."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import sqlalchemy as sa

import harborrag_adapters.repositories.database.control_plane as control_plane

pytestmark = pytest.mark.unit

_MIGRATION = (
    Path(control_plane.__file__).parent
    / "alembic"
    / "versions"
    / "0056_message_access_fingerprint.py"
)
_LOCK_TIMEOUT = ("execute", "SET LOCAL lock_timeout = '5s'")


class _RecordingOp:
    """The slice of ``alembic.op`` the migration calls, recorded in order.

    Args:
        dialect: Name of the dialect ``get_bind`` reports.
    """

    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.calls: list[tuple[object, ...]] = []

    def get_bind(self) -> SimpleNamespace:
        """Return a stand-in connection of the dialect."""
        return SimpleNamespace(dialect=SimpleNamespace(name=self.dialect))

    def execute(self, statement: str) -> None:
        """Record a raw statement."""
        self.calls.append(("execute", statement))

    def add_column(self, table: str, column: sa.Column[str]) -> None:
        """Record the table, name, type and nullability of an added column."""
        self.calls.append(("add_column", table, column.name, repr(column.type), column.nullable))

    @contextmanager
    def batch_alter_table(self, table: str) -> Iterator[SimpleNamespace]:
        """Yield a batch whose ``drop_column`` records the table and column."""
        yield SimpleNamespace(
            drop_column=lambda name: self.calls.append(("drop_column", table, name))
        )


def _migration(op: _RecordingOp) -> ModuleType:
    """Load the 0056 revision file with ``op`` in place of ``alembic.op``."""
    spec = importlib.util.spec_from_file_location("migration_0056", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = op  # type: ignore[attr-defined]  # the recorder stands in for alembic.op
    return module


def test_fingerprint_migration_adds_a_nullable_column_and_drops_it_on_downgrade() -> None:
    """0056 adds a nullable 64-character ``access_fingerprint``; the downgrade drops it.

    The revision follows 0055, and both directions bound the lock wait first on PostgreSQL.

    Mutants killed: a NOT NULL column, which every row written before 0056 would break; a
    column too short for a SHA-256 hex digest; a downgrade that leaves the column.
    """
    upgrade = _RecordingOp("postgresql")
    downgrade = _RecordingOp("postgresql")
    module = _migration(upgrade)

    module.upgrade()
    module.op = downgrade  # type: ignore[attr-defined]  # the recorder stands in for alembic.op
    module.downgrade()

    assert (module.revision, module.down_revision) == ("0056", "0055")
    assert upgrade.calls == [
        _LOCK_TIMEOUT,
        (
            "add_column",
            "conversation_messages",
            "access_fingerprint",
            "String(length=64)",
            True,
        ),
    ]
    assert downgrade.calls == [
        _LOCK_TIMEOUT,
        ("drop_column", "conversation_messages", "access_fingerprint"),
    ]


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_sqlite_sets_no_lock_timeout(direction: str) -> None:
    """SQLite has no ``lock_timeout``, so neither direction sends one there."""
    op = _RecordingOp("sqlite")

    getattr(_migration(op), direction)()

    assert op.calls
    assert all(call[0] != "execute" for call in op.calls)
