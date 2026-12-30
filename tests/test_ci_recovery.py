"""Monthly restore check on a disposable control-plane database."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from harborrag_adapters.repositories.database.control_plane.migrations import (
    head_revision,
    run_migrations,
)


@pytest.mark.smoke
def test_restore_control_plane_snapshot(tmp_path: Path) -> None:
    """Recover the last committed tenant and reopen the restored schema with the app migrator."""
    live = tmp_path / "control.db"
    snapshot = tmp_path / "snapshot.db"
    restored = tmp_path / "restored.db"
    run_migrations(f"sqlite+aiosqlite:///{live}")
    with closing(sqlite3.connect(live)) as source, closing(sqlite3.connect(snapshot)) as backup:
        source.execute(
            "INSERT INTO tenants (tenant_id, created_at) VALUES ('restore-test', CURRENT_TIMESTAMP)"
        )
        source.commit()
        source.backup(backup)
    with closing(sqlite3.connect(snapshot)) as backup, closing(sqlite3.connect(restored)) as target:
        backup.backup(target)

    dsn = f"sqlite+aiosqlite:///{restored}"
    run_migrations(dsn)
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            head_revision(dsn),
        )
        assert db.execute(
            "SELECT tenant_id FROM tenants WHERE tenant_id='restore-test'"
        ).fetchone() == ("restore-test",)
