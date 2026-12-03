"""The squashed baseline adopts 2.0.0 databases and refuses pre-2.0.0 ones."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.script import Script, ScriptDirectory

from harborrag_adapters.repositories.database.control_plane.migrations import (
    BASELINE_REVISION,
    SQUASHED_HEAD_REVISION,
    _build_config,
    run_migrations,
)
from harborrag_adapters.repositories.errors import SchemaBelowUpgradeFloorError

# 2.0.0a2 shipped with the database at 0040.
_ALPHA_REVISION = "0040"


def _stamp(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("SELECT version_num FROM alembic_version")]
    finally:
        connection.close()


def _database_stamped(tmp_path: Path, revision: str) -> tuple[Path, str]:
    """A database with the full 2.0.0 schema and one row, stamped at ``revision``.

    The baseline creates exactly the schema 0001-0049 produced, so stamping a
    baseline-built database stands in for one a 2.0.0 build migrated.
    """
    path = tmp_path / "control.db"
    dsn = f"sqlite+aiosqlite:///{path}"
    run_migrations(dsn)
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO singleton_leases (name, holder, expires_at) VALUES ('kept', 'me', ?)",
        ("2026-12-02 00:00:00",),
    )
    connection.execute("UPDATE alembic_version SET version_num = ?", (revision,))
    connection.commit()
    connection.close()
    return path, dsn


def _packaged_revisions(tmp_path: Path) -> list[Script]:
    config = _build_config(f"sqlite+aiosqlite:///{tmp_path}/unused.db")
    return list(ScriptDirectory.from_config(config).walk_revisions())


def test_the_history_starts_at_the_baseline(tmp_path: Path) -> None:
    bases = [
        script.revision for script in _packaged_revisions(tmp_path) if not script.down_revision
    ]

    assert bases == [BASELINE_REVISION]


def test_no_new_revision_reuses_a_retired_id(tmp_path: Path) -> None:
    """0001-0049 mean "pre-2.0.0" or "2.0.0's head" to the re-stamp; new IDs start at 0050."""
    retired = {f"{number:04d}" for number in range(1, 50)}

    reused = [s.revision for s in _packaged_revisions(tmp_path) if s.revision in retired]

    assert reused == []


def test_a_fresh_database_is_built_from_the_baseline(tmp_path: Path) -> None:
    path = tmp_path / "control.db"

    run_migrations(f"sqlite+aiosqlite:///{path}")

    assert _stamp(path) == [BASELINE_REVISION]


def test_a_database_migrated_by_2_0_0_is_restamped_without_touching_data(
    tmp_path: Path,
) -> None:
    path, dsn = _database_stamped(tmp_path, SQUASHED_HEAD_REVISION)

    run_migrations(dsn)

    assert _stamp(path) == [BASELINE_REVISION]
    connection = sqlite3.connect(path)
    rows = connection.execute("SELECT name, holder FROM singleton_leases").fetchall()
    connection.close()
    assert rows == [("kept", "me")]


def test_restamping_twice_is_a_no_op(tmp_path: Path) -> None:
    path, dsn = _database_stamped(tmp_path, SQUASHED_HEAD_REVISION)

    run_migrations(dsn)
    run_migrations(dsn)

    assert _stamp(path) == [BASELINE_REVISION]


def test_a_pre_2_0_0_database_is_refused_and_left_as_it_was(tmp_path: Path) -> None:
    path, dsn = _database_stamped(tmp_path, _ALPHA_REVISION)

    with pytest.raises(SchemaBelowUpgradeFloorError) as caught:
        run_migrations(dsn)

    assert caught.value.database_revision == _ALPHA_REVISION
    assert "2.0.x" in str(caught.value)
    assert _stamp(path) == [_ALPHA_REVISION]


def test_the_models_match_the_migrated_schema(tmp_path: Path) -> None:
    """A model change without a revision shows up here, not on a customer's database."""
    import sqlalchemy as sa
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    from harborrag_adapters.repositories.database.control_plane.schemas import Base
    from harborrag_adapters.repositories.database.ingestion_control.schema import (
        METADATA as INGESTION_METADATA,
    )

    path = tmp_path / "control.db"
    run_migrations(f"sqlite+aiosqlite:///{path}")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": True})
            differences = compare_metadata(context, (Base.metadata, INGESTION_METADATA))
    finally:
        engine.dispose()

    assert differences == []


@pytest.mark.asyncio
async def test_a_pre_2_0_0_database_is_refused_from_a_running_loop(tmp_path: Path) -> None:
    """Lifespan startup runs Alembic on a worker thread; the error must survive the hop."""
    _, dsn = _database_stamped(tmp_path, "0001")

    with pytest.raises(SchemaBelowUpgradeFloorError) as caught:
        run_migrations(dsn)

    assert caught.value.database_revision == "0001"
