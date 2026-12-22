"""The SQL migration 0057 sends to PostgreSQL, rendered without a server."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

import harborrag_adapters.repositories.database.control_plane as control_plane

pytestmark = pytest.mark.unit

_MIGRATION = (
    Path(control_plane.__file__).parent
    / "alembic"
    / "versions"
    / "0057_schedule_waiting_slot_and_counted_runs.py"
)


def _statements(direction: str) -> list[str]:
    """Render ``upgrade`` or ``downgrade`` of 0057 as PostgreSQL statements."""
    rendered = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": rendered}
    )
    spec = importlib.util.spec_from_file_location("migration_0057", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(context):
        getattr(module, direction)()
    return [line.rstrip(";") for line in rendered.getvalue().splitlines() if line]


def test_0057_bounds_its_lock_wait_and_adds_nullable_columns_on_postgres() -> None:
    """Kills the mutants: no lock timeout in a direction, a NOT NULL column, and plain JSON."""
    assert _statements("upgrade") == [
        "SET LOCAL lock_timeout = '5s'",
        "ALTER TABLE schedules ADD COLUMN queued_due_at TIMESTAMP WITH TIME ZONE",
        "ALTER TABLE schedules ADD COLUMN counted_runs JSONB",
    ]
    assert _statements("downgrade") == [
        "SET LOCAL lock_timeout = '5s'",
        "ALTER TABLE schedules DROP COLUMN counted_runs",
        "ALTER TABLE schedules DROP COLUMN queued_due_at",
    ]
