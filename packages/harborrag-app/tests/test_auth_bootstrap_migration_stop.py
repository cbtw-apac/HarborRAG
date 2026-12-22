"""``harborrag auth bootstrap-admin --migrate`` says why a migration stopped, and only that."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from click.testing import Result
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from typer.testing import CliRunner

from harborrag_adapters.repositories.database.control_plane import migrations
from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    ACCESS_READER_ROLE,
)
from harborrag_adapters.repositories.errors import MigrationStoppedError
from harborrag_app.cli.commands.auth_keys import MANAGEMENT_DSN_FILE_ENV
from harborrag_app.cli.main import app

pytestmark = pytest.mark.acl

WriteDsn = Callable[[str], None]
UNAVAILABLE_EXIT = 6


@pytest.fixture
def write_dsn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WriteDsn:
    """Return a writer of the management DSN file the command reads, outside any checkout."""
    monkeypatch.setattr("harborrag_app.cli.project.find_legacy_checkout", lambda *a, **k: None)
    dsn_file = tmp_path / "management.dsn"
    monkeypatch.setenv(MANAGEMENT_DSN_FILE_ENV, str(dsn_file))

    def write(dsn: str) -> None:
        dsn_file.write_text(dsn, encoding="utf-8")
        dsn_file.chmod(0o600)

    return write


def _bootstrap_and_migrate(secret_output: Path) -> Result:
    """Run the command with ``--migrate`` and JSON output."""
    arguments = ["auth", "bootstrap-admin", "--tenant", "acme", "--email", "admin@example.com"]
    arguments += ["--name", "Admin User", "--expires-in", "1d", "--migrate", "-o", "json"]
    return CliRunner().invoke(app, [*arguments, "--secret-output", str(secret_output)])


def _error(result: Result) -> dict[str, Any]:
    """Return the error the command printed."""
    return json.loads(result.stderr)["error"]


def _fail_migrations(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    """Make applying the pending migrations raise ``failure``."""

    def refuse(dsn: str) -> None:
        raise failure

    monkeypatch.setattr(migrations, "run_migrations", refuse)


@pytest.mark.unit
def test_migrate_stopped_on_purpose_prints_the_reason_and_the_hint(
    write_dsn: WriteDsn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator reads what to run, and no key file is left behind.

    Kills the mutant that lets the stop reach the error boundary, which prints only
    "Internal server error".
    """
    write_dsn(os.environ["HARBORRAG_CONTROL_DB_URL"])
    _fail_migrations(monkeypatch, MigrationStoppedError("the role can log in", "Run X first."))
    output = tmp_path / "admin.key"

    result = _bootstrap_and_migrate(output)

    assert result.exit_code == UNAVAILABLE_EXIT, result.stderr
    assert _error(result)["code"] == "not_ready"
    assert "the role can log in. Run X first." in _error(result)["message"]
    assert not output.exists()


@pytest.mark.unit
def test_migrate_failing_on_another_database_error_prints_no_statement(
    write_dsn: WriteDsn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure nobody raised on purpose stays generic, because its text can hold row values.

    Kills the mutant that prints the text of every database error.
    """
    write_dsn(os.environ["HARBORRAG_CONTROL_DB_URL"])
    statement = "UPDATE acl_api_keys SET secret_hash = :secret_hash"
    failure = sa.exc.DBAPIError(statement, {"secret_hash": "canary-hash"}, Exception("denied"))
    _fail_migrations(monkeypatch, failure)

    result = _bootstrap_and_migrate(tmp_path / "admin.key")

    assert result.exit_code == 1
    assert _error(result)["message"] == "Internal server error"
    assert not any(text in result.stderr for text in ("acl_api_keys", "canary-hash", "denied"))


def _execute(url: sa.URL, statement: str) -> None:
    """Run one statement in its own transaction."""

    async def run() -> None:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                await connection.execute(sa.text(statement))
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
def test_migrate_on_postgres_names_the_command_that_lets_the_upgrade_pass(
    acl_postgres_url: sa.URL, write_dsn: WriteDsn, tmp_path: Path
) -> None:
    """The stop of a real migration is readable, and running its command is enough.

    Kills the mutants: the raised message or its hint read from where the driver does not
    keep it, and the statement printed with them.
    """
    dsn = acl_postgres_url.render_as_string(hide_password=False)
    write_dsn(dsn)
    command.downgrade(migrations._build_config(dsn), "0056")
    _execute(acl_postgres_url, f"ALTER ROLE {ACCESS_READER_ROLE} LOGIN")
    try:
        stopped = _bootstrap_and_migrate(tmp_path / "stopped.key")
    finally:
        _execute(acl_postgres_url, f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN")
    passed = _bootstrap_and_migrate(tmp_path / "passed.key")

    assert stopped.exit_code == UNAVAILABLE_EXIT, stopped.stderr
    message = _error(stopped)["message"]
    assert f"{ACCESS_READER_ROLE} can log in" in message
    assert "HARBORRAG_ACCESS_DB_URL" in message
    assert f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN" in message
    assert "RAISE" not in stopped.stderr
    assert "pg_roles" not in stopped.stderr
    assert passed.exit_code == 0, passed.stderr
