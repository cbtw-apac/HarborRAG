"""Run the CLI preflight against a real, isolated control database."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from canary_stack import TENANT, WORKER_ROOT, hermetic_cli
from pydantic import SecretStr

from harborrag_app.cli import invoke
from harborrag_app.cli import main as cli
from harborrag_app.cli.acl_canary_sink import OperationsSourceSink
from harborrag_core.security.canary_corpus import TENANT_A, CanaryProject, CanarySource
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.graybox, pytest.mark.acl]


async def _seed_foreign_source(settings: RuntimeSettings, host_root: Path) -> None:
    """Create a real local-file connection with the same key as the removable extra."""
    async with invoke.local_operations(settings=settings) as operations:
        sink = OperationsSourceSink(operations, host_root=host_root, worker_root=WORKER_ROOT)
        await sink.ensure_project(CanaryProject("unrelated", "Unrelated", TENANT_A))
        await sink.ensure_source(CanarySource("extra", "unrelated", "synthetic"), tenant_id=TENANT)


def _connections(database: Path) -> list[tuple[str, str, str, int]]:
    """Read every connection including rows hidden by soft deletion."""
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(
            "SELECT project_id, connection_id, status, version FROM sources"
        ).fetchall()


def test_cli_refuses_foreign_source_in_the_configured_database(
    cli_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI must preserve an unrelated connection before creating any canary source."""
    hermetic_cli(cli_project, tmp_path / "home", monkeypatch)
    database = tmp_path / "stack.db"
    dsn = f"sqlite+aiosqlite:///{database}"
    (cli_project / "management.dsn").write_text(dsn, encoding="utf-8")
    # An ambient URL cannot override the settings supplied to local operations.
    ambient = tmp_path / "other.db"
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", f"sqlite+aiosqlite:///{ambient}")
    settings = RuntimeSettings(control_db_url=SecretStr(dsn))
    asyncio.run(_seed_foreign_source(settings, cli_project / "docs"))
    assert not ambient.exists()
    before = _connections(database)
    assert len(before) == 1 and before[0][:2] == ("unrelated", "extra")

    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", dsn)
    code = cli.main(["acl", "canary-reset", "--yes", "-o", "json"])
    captured = capsys.readouterr()

    assert code == 2, captured.err
    assert "foreign_source" in captured.err and "extra" in captured.err
    assert _connections(database) == before
    assert not (cli_project / ".harborrag" / "acl-canary" / "keys.json").exists()
