"""The control-plane migration runner: newer-build detection and one transaction per revision."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from textwrap import dedent

import pytest
from alembic import command
from sqlalchemy.exc import DBAPIError

import harborrag_adapters.repositories.database.control_plane as control_plane
from harborrag_adapters.repositories.database.control_plane.migrations import (
    _build_config,
    head_revision,
    run_migrations,
)
from harborrag_adapters.repositories.errors import MigrationStoppedError, SchemaAheadOfBuildError

pytestmark = pytest.mark.unit

_PACKAGED_ENV = Path(control_plane.__file__).parent / "alembic" / "env.py"

# A revision this build will never ship; a real case is a feature branch's 0043
# against a build whose newest script is 0040.
_NEWER_REVISION = "9999"


def _migrated_by_a_newer_build(tmp_path: Path) -> str:
    """A control DB at this build's head, then stamped at a revision it does not ship."""
    path = tmp_path / "control.db"
    dsn = f"sqlite+aiosqlite:///{path}"
    run_migrations(dsn)
    connection = sqlite3.connect(path)
    connection.execute("UPDATE alembic_version SET version_num = ?", (_NEWER_REVISION,))
    connection.commit()
    connection.close()
    return dsn


def test_database_ahead_of_this_build_names_both_revisions(tmp_path: Path) -> None:
    """Both the stamped revision and this build's head are reported."""
    dsn = _migrated_by_a_newer_build(tmp_path)

    with pytest.raises(SchemaAheadOfBuildError) as caught:
        run_migrations(dsn)

    assert caught.value.database_revision == _NEWER_REVISION
    assert caught.value.build_head == head_revision(dsn)


@pytest.mark.asyncio
async def test_database_ahead_of_this_build_is_named_from_a_running_loop(tmp_path: Path) -> None:
    """Lifespan startup runs Alembic on a worker thread; the error must survive the hop."""
    dsn = _migrated_by_a_newer_build(tmp_path)

    with pytest.raises(SchemaAheadOfBuildError) as caught:
        run_migrations(dsn)

    assert caught.value.database_revision == _NEWER_REVISION
    assert caught.value.build_head == head_revision(dsn)


class _ServerError(Exception):
    """A PostgreSQL error with the fields asyncpg gives it.

    Args:
        sqlstate: The error's SQLSTATE.
        hint: The error's hint, if it has one.
    """

    def __init__(self, sqlstate: str, hint: str | None) -> None:
        self.message = "the role can log in"
        self.sqlstate = sqlstate
        self.hint = hint
        super().__init__(self.message)


def _fail_upgrade(monkeypatch: pytest.MonkeyPatch, error: _ServerError) -> None:
    """Make the upgrade fail with ``error``, wrapped as SQLAlchemy's asyncpg dialect wraps it."""

    def upgrade(*args: object) -> None:
        wrapped = Exception(str(error))
        wrapped.__cause__ = error
        raise DBAPIError("UPDATE canary SET value = :value", {"value": "canary-row"}, wrapped)

    monkeypatch.setattr(command, "upgrade", upgrade)


@pytest.mark.parametrize(
    ("hint", "expected"),
    [
        ("Run X first.", "the migrations stopped: the role can log in. Run X first."),
        (None, "the migrations stopped: the role can log in"),
    ],
    ids=["with_hint", "without_hint"],
)
def test_upgrade_stopped_by_a_raised_exception_keeps_only_its_message_and_hint(
    monkeypatch: pytest.MonkeyPatch, hint: str | None, expected: str
) -> None:
    """A migration's own stop is told apart, without the statement and its parameters.

    Kills the mutants: the database error's whole text kept, which quotes both, and a
    missing hint printed as ``None``.
    """
    _fail_upgrade(monkeypatch, _ServerError("P0001", hint))

    with pytest.raises(MigrationStoppedError) as stopped:
        run_migrations("sqlite+aiosqlite://")

    assert str(stopped.value) == expected
    assert isinstance(stopped.value.__cause__, DBAPIError)


def test_upgrade_failing_with_another_sqlstate_raises_the_database_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kills the mutant that takes every database error for a stop on purpose."""
    _fail_upgrade(monkeypatch, _ServerError("42501", None))

    with pytest.raises(DBAPIError):
        run_migrations("sqlite+aiosqlite://")


def _script_directory(tmp_path: Path, revisions: dict[str, str]) -> Path:
    """A throwaway Alembic script directory: the packaged env.py plus the given r1, r2 bodies."""
    scripts = tmp_path / "scripts"
    (scripts / "versions").mkdir(parents=True)
    shutil.copy(_PACKAGED_ENV, scripts / "env.py")
    (scripts / "script.py.mako").write_text("")
    previous = "None"
    for revision, upgrade_body in revisions.items():
        header = f"revision = {revision!r}\ndown_revision = {previous}\n\n"
        body = dedent(upgrade_body).strip("\n")
        indented = "\n".join(f"    {line}" for line in body.splitlines())
        (scripts / "versions" / f"{revision}.py").write_text(
            f"import sqlalchemy as sa\nfrom alembic import op\n\n{header}"
            f"def upgrade() -> None:\n{indented}\n\n\ndef downgrade() -> None:\n    pass\n"
        )
        previous = repr(revision)
    return scripts


def _upgrade_expecting_failure(tmp_path: Path, scripts: Path) -> Path:
    """Run ``upgrade head`` on a fresh SQLite file; the failing revision must raise."""
    database = tmp_path / "migrating.db"
    config = _build_config(f"sqlite+aiosqlite:///{database}")
    config.set_main_option("script_location", str(scripts))
    with pytest.raises(RuntimeError, match="boom"):
        command.upgrade(config, "head")
    return database


def _query(database: Path, statement: str) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(database)
    try:
        return connection.execute(statement).fetchall()
    finally:
        connection.close()


def test_failed_revision_keeps_earlier_revisions_committed(tmp_path: Path) -> None:
    """Kills the mutant that runs every revision inside one ``engine.begin()`` transaction."""
    scripts = _script_directory(
        tmp_path,
        {
            "r1": 'op.create_table("t1", sa.Column("id", sa.Integer))',
            "r2": 'raise RuntimeError("boom")',
        },
    )

    database = _upgrade_expecting_failure(tmp_path, scripts)

    assert _query(database, "SELECT name FROM sqlite_master WHERE name = 't1'") == [("t1",)]
    assert _query(database, "SELECT version_num FROM alembic_version") == [("r1",)]


def test_autocommit_block_commits_inside_a_revision(tmp_path: Path) -> None:
    """A committed batch survives a later failure in the revision.

    This checks that the ``autocommit_block`` batch stays committed, not that the
    revision's other DDL rolls back. SQLite itself can roll DDL back, but the sqlite3
    driver's legacy transaction control opens no transaction before the first write, so
    DDL issued before it commits on its own. The mutant that drops
    ``transaction_per_migration`` is therefore killed on PostgreSQL, by
    ``test_autocommit_block_postgres.py``.
    """
    scripts = _script_directory(
        tmp_path,
        {
            "r1": """
                op.create_table("t1", sa.Column("id", sa.Integer))
                with op.get_context().autocommit_block():
                    op.execute("INSERT INTO t1 (id) VALUES (1)")
                raise RuntimeError("boom")
            """,
        },
    )

    database = _upgrade_expecting_failure(tmp_path, scripts)

    assert _query(database, "SELECT id FROM t1") == [(1,)]
    assert _query(database, "SELECT version_num FROM alembic_version") == []
