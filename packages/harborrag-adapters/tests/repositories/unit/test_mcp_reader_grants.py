"""Migrations 0051 and 0055 and the MCP server's grant check agree on what the MCP login reads."""

from __future__ import annotations

import importlib.util
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from sqlalchemy.sql.elements import TextClause

import harborrag_adapters.repositories.database.control_plane as control_plane
from harborrag_adapters.repositories.database.control_plane.reader_grants import (
    MCP_READER_LOGIN,
    MCP_READER_TABLES,
    tables_beyond_reader_grants,
)
from harborrag_adapters.repositories.database.control_plane.schemas import Base
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    METADATA as INGESTION_METADATA,
)
from harborrag_core.contracts.errors import HarborUnavailableError

pytestmark = pytest.mark.unit

_VERSIONS = Path(control_plane.__file__).parent / "alembic" / "versions"
_MIGRATION = _VERSIONS / "0051_mcp_reader_grants.py"
_KEY_MOVE_MIGRATION = _VERSIONS / "0055_mcp_keys_to_access_keys.py"
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
OTHER_LOGIN = "harbor_owner"
"""A login that is not the MCP server's."""


class _RecordingOp:
    """The slice of ``alembic.op`` the migration calls, recorded in order.

    Args:
        dialect: Dialect name the migration sees.
        as_sql: Stand for Alembic's offline mode, in which 0055 moves no key and so needs
            no connection.
    """

    def __init__(self, dialect: str, *, as_sql: bool = False) -> None:
        self.dialect = dialect
        self.as_sql = as_sql
        self.statements: list[str] = []

    def get_context(self) -> SimpleNamespace:
        return SimpleNamespace(dialect=SimpleNamespace(name=self.dialect), as_sql=self.as_sql)

    def execute(self, statement: str) -> None:
        self.statements.append(statement)


def _migration(op: _RecordingOp, path: Path = _MIGRATION) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"migration_{path.name[:4]}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = op  # type: ignore[attr-defined]  # the recording stand-in for alembic.op
    return module


def _upgrade_sql() -> str:
    op = _RecordingOp("postgresql")
    _migration(op).upgrade()
    return "\n".join(op.statements)


def _key_move_statements(direction: str) -> list[str]:
    """Return what 0055 runs on PostgreSQL in offline mode: its DDL and grants, no key."""
    op = _RecordingOp("postgresql", as_sql=True)
    getattr(_migration(op, _KEY_MOVE_MIGRATION), direction)()
    return op.statements


def test_migration_grants_exactly_the_tables_the_server_checks() -> None:
    """0051's tables, less those 0055 revokes and plus those it grants, are the allow-list.

    Kills the mutants: ``mcp_api_keys`` kept in the server's list, and a table 0055
    grants left out of it.
    """
    granted = _migration(_RecordingOp("postgresql"))._MCP_READER_TABLES
    moved = _migration(_RecordingOp("postgresql"), _KEY_MOVE_MIGRATION)
    added, removed = moved._MCP_READER_TABLES_ADDED, moved._MCP_READER_TABLES_REMOVED
    key_move_sql = "\n".join(_key_move_statements("upgrade"))

    assert len(granted) == len(set(granted))
    assert (set(granted) - set(removed)) | set(added) == MCP_READER_TABLES
    for table in granted:
        assert f"'{table}'" in _upgrade_sql()
    for table in added:
        assert f"GRANT SELECT ON TABLE public.{table} TO harborrag_mcp_read" in key_move_sql
    for table in removed:
        assert f"REVOKE ALL ON TABLE public.{table} FROM harborrag_mcp_read" in key_move_sql


def test_0055_moves_the_mcp_reader_grant_to_acl_api_keys() -> None:
    """0055 swaps ``mcp_api_keys`` for ``acl_api_keys``, only where the role exists.

    The downgrade swaps them back. Kills the mutants: the revoke of ``mcp_api_keys``
    dropped, which stops the MCP server from starting, and an unguarded GRANT, which
    fails on a database without the MCP roles.
    """
    moved = _migration(_RecordingOp("postgresql"), _KEY_MOVE_MIGRATION)
    upgrade = "\n".join(_key_move_statements("upgrade"))
    downgrade = "\n".join(_key_move_statements("downgrade"))

    assert moved._MCP_READER_TABLES_ADDED == ("acl_api_keys",)
    assert moved._MCP_READER_TABLES_REMOVED == ("mcp_api_keys",)
    for statements in (upgrade, downgrade):
        assert "IF to_regrole('harborrag_mcp_read') IS NOT NULL THEN" in statements
    assert "GRANT SELECT ON TABLE public.acl_api_keys TO harborrag_mcp_read" in upgrade
    assert "REVOKE ALL ON TABLE public.mcp_api_keys FROM harborrag_mcp_read" in upgrade
    assert "GRANT SELECT ON TABLE public.mcp_api_keys TO harborrag_mcp_read" in downgrade
    assert "REVOKE ALL ON TABLE public.acl_api_keys FROM harborrag_mcp_read" in downgrade
    for statements in (upgrade, downgrade):
        assert set(re.findall(r"\bGRANT (\w+) ON\b", statements)) == {"SELECT"}


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_0055_sets_the_lock_timeout_first_on_postgres(direction: str) -> None:
    """Migration 0055 sets the lock timeout first, in both directions, on PostgreSQL."""
    assert _key_move_statements(direction)[0] == _LOCK_TIMEOUT


def test_every_allow_listed_table_is_a_control_plane_table() -> None:
    """Every table the MCP reader may read exists in the control-plane or ingestion metadata."""
    tables = set(Base.metadata.tables) | set(INGESTION_METADATA.tables)

    assert MCP_READER_TABLES <= tables


def test_migration_creates_the_login_the_server_checks() -> None:
    """The upgrade SQL creates the NOLOGIN reader role the MCP server checks at startup."""
    assert f"CREATE ROLE {MCP_READER_LOGIN} NOLOGIN" in _upgrade_sql()


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migration_does_nothing_on_sqlite(direction: str) -> None:
    """On SQLite both upgrade and downgrade emit no statements."""
    op = _RecordingOp("sqlite")

    getattr(_migration(op), direction)()

    assert op.statements == []


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migration_sets_the_lock_timeout_first_on_postgres(direction: str) -> None:
    """On PostgreSQL both directions open with the lock timeout before any grant or revoke."""
    op = _RecordingOp("postgresql")

    getattr(_migration(op), direction)()

    assert op.statements[0] == _LOCK_TIMEOUT


def test_upgrade_grants_only_reads_and_sets_no_password() -> None:
    """The upgrade grants only CONNECT, USAGE and SELECT, with no blanket grant or password."""
    statements = _upgrade_sql().upper()

    granted = set(re.findall(r"\bGRANT (\w+) ON\b", statements))
    assert granted == {"CONNECT", "USAGE", "SELECT"}
    assert "GRANT HARBORRAG_MCP_READ TO HARBORRAG_MCP" in statements
    assert "REVOKE ALL ON TABLE PUBLIC.%I FROM HARBORRAG_MCP, HARBORRAG_MCP_READ" in statements
    assert "ON ALL TABLES" not in statements
    for clause in ("PASSWORD", "ON TABLES TO"):
        assert clause not in statements


def test_upgrade_removes_role_attributes_only_where_they_are_set() -> None:
    """A CREATEROLE migrator may not name SUPERUSER at all, even to turn it off."""
    statements = _upgrade_sql().upper()

    assert not re.search(r"ALTER ROLE HARBORRAG_MCP\w* NO", statements)
    for column, clause in (
        ("ROLSUPER", "NOSUPERUSER"),
        ("ROLCREATEDB", "NOCREATEDB"),
        ("ROLCREATEROLE", "NOCREATEROLE"),
        ("ROLREPLICATION", "NOREPLICATION"),
        ("ROLBYPASSRLS", "NOBYPASSRLS"),
    ):
        assert f"CASE WHEN {column} THEN '{clause}' END" in statements
    assert "REVOKE CREATE ON SCHEMA PUBLIC FROM PUBLIC" in statements


def test_downgrade_restores_no_broader_grant() -> None:
    """The downgrade only revokes the reader role's table access and grants nothing."""
    op = _RecordingOp("postgresql")

    _migration(op).downgrade()

    statements = "\n".join(op.statements).upper()
    assert "REVOKE ALL ON TABLE PUBLIC.%I FROM HARBORRAG_MCP_READ" in statements
    assert not re.search(r"\bGRANT\b", statements)


class _Connection:
    """Answers the readable-tables query with fixed names and keeps the statement."""

    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names
        self.statement: TextClause | None = None

    async def scalar(self, statement: TextClause) -> str:
        assert str(statement) == "SELECT session_user"
        return OTHER_LOGIN

    async def scalars(self, statement: TextClause) -> Iterator[str]:
        self.statement = statement
        return iter(self.names)


class _Engine:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_Connection]:
        yield self.connection


class _UnreachableEngine:
    def connect(self) -> None:
        raise OSError("connection refused")


@pytest.mark.asyncio
async def test_tables_beyond_reader_grants_returns_the_readable_tables_off_the_list() -> None:
    """Write, database and schema entries are never on the list, so they always come back.

    The answer names the login the server reports, not the MCP login. Kills the mutants: a
    write on an allow-listed table filtered out with its name, and the login assumed to be
    ``harborrag_mcp``.
    """
    connection = _Connection(
        (
            "acl_api_keys",
            "documents",
            "ingestion_tasks",
            "mcp_api_keys",
            "write acl_api_keys",
            "database harbor",
            "schema public",
        )
    )

    reach = await tables_beyond_reader_grants(_Engine(connection))  # type: ignore[arg-type]  # a stand-in engine

    assert reach.beyond == (
        "ingestion_tasks",
        "mcp_api_keys",
        "write acl_api_keys",
        "database harbor",
        "schema public",
    )
    assert reach.login == OTHER_LOGIN


@pytest.mark.asyncio
async def test_tables_beyond_reader_grants_keys_on_the_session_user() -> None:
    """``ALTER ROLE <login> SET role`` changes ``current_user`` but not the session user.

    Kills: a filter on one login's name, which answers nothing for every other login.
    """
    connection = _Connection(())

    await tables_beyond_reader_grants(_Engine(connection))  # type: ignore[arg-type]  # a stand-in engine

    assert connection.statement is not None
    assert "pg_has_role(session_user" in str(connection.statement)
    assert "session_user =" not in str(connection.statement)
    assert "current_user" not in str(connection.statement)


@pytest.mark.asyncio
async def test_tables_beyond_reader_grants_is_empty_when_only_allowed_tables_are_readable() -> None:
    """A reader that can read only the allow-listed tables has no table beyond its grants."""
    connection = _Connection(tuple(sorted(MCP_READER_TABLES)))

    reach = await tables_beyond_reader_grants(_Engine(connection))  # type: ignore[arg-type]  # a stand-in engine

    assert reach.beyond == ()


@pytest.mark.asyncio
async def test_tables_beyond_reader_grants_names_an_unreachable_database() -> None:
    """An unreachable database raises HarborUnavailableError, not an empty grant list."""
    with pytest.raises(HarborUnavailableError, match="grants cannot be read"):
        await tables_beyond_reader_grants(_UnreachableEngine())  # type: ignore[arg-type]  # a stand-in engine


@pytest.mark.asyncio
async def test_tables_beyond_reader_grants_leaves_out_relations_an_extension_owns() -> None:
    """``pg_stat_statements`` and PostGIS put views anyone may read in ``public``."""
    connection = _Connection(())

    await tables_beyond_reader_grants(_Engine(connection))  # type: ignore[arg-type]  # a stand-in engine

    assert connection.statement is not None
    assert "d.deptype = 'e'" in str(connection.statement)
