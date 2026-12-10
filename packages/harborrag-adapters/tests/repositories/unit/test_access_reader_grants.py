"""Migration 0053 and the access write check agree on what the search login may read."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import harborrag_adapters.repositories.database.control_plane as control_plane
from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    ACCESS_READER_ROLE,
    ACCESS_SEARCH_LOGIN,
    ACL_READER_COLUMNS,
    ACL_READER_TABLES,
    ACL_TABLES,
    acl_tables_writable,
)
from harborrag_adapters.repositories.database.control_plane.schemas import Base
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    METADATA as INGESTION_METADATA,
)
from harborrag_core.contracts.errors import HarborUnavailableError

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_MIGRATION = (
    Path(control_plane.__file__).parent / "alembic" / "versions" / "0053_access_reader_role.py"
)
_WHOLE_TABLE_GRANT = re.compile(r"\bGRANT SELECT ON TABLE public\.(\w+) TO (\w+)")
_COLUMN_GRANT = re.compile(r"\bGRANT SELECT \(([^)]*)\) ON TABLE public\.(\w+) TO (\w+)")
_GRANTED_PRIVILEGE = re.compile(r"\bGRANT (\w+)(?: \([^)]*\))? ON\b")


class _RecordingOp:
    """The slice of ``alembic.op`` the migration calls, recorded in order."""

    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.statements: list[str] = []

    def get_context(self) -> SimpleNamespace:
        return SimpleNamespace(dialect=SimpleNamespace(name=self.dialect))

    def execute(self, statement: str) -> None:
        self.statements.append(statement)


def _migration(op: _RecordingOp) -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0053", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = op  # type: ignore[attr-defined]  # the recording stand-in for alembic.op
    return module


def _sql(direction: str) -> str:
    op = _RecordingOp("postgresql")
    getattr(_migration(op), direction)()
    return "\n".join(op.statements)


def test_migration_grants_exactly_the_mirrored_tables_and_columns() -> None:
    """The frozen lists, and the GRANTs built from them, equal the mirror the check reads."""
    migration = _migration(_RecordingOp("postgresql"))
    frozen_tables = migration._ACL_READER_TABLES
    frozen_columns = migration._ACL_READER_COLUMNS
    upgrade = _sql("upgrade")

    whole_tables = {table for table, _grantee in _WHOLE_TABLE_GRANT.findall(upgrade)}
    column_grants = {
        table: frozenset(columns.split(", "))
        for columns, table, _grantee in _COLUMN_GRANT.findall(upgrade)
    }
    grantees = {
        match[-1] for match in _WHOLE_TABLE_GRANT.findall(upgrade) + _COLUMN_GRANT.findall(upgrade)
    }

    assert len(frozen_tables) == len(set(frozen_tables))
    assert set(frozen_tables) == ACL_READER_TABLES
    assert {table: frozenset(columns) for table, columns in frozen_columns.items()} == dict(
        ACL_READER_COLUMNS
    )
    assert whole_tables == ACL_READER_TABLES - set(ACL_READER_COLUMNS)
    assert column_grants == dict(ACL_READER_COLUMNS)
    assert grantees == {ACCESS_READER_ROLE}


def test_migration_never_grants_users_or_audit_log() -> None:
    """Kills the mutants ``acl_users`` or ``acl_audit_log`` added to the frozen list.

    The check that PUBLIC holds nothing on the access tables names both tables, so
    only a GRANT on either counts.
    """
    upgrade = _sql("upgrade")

    for table in ("acl_users", "acl_audit_log"):
        assert table in ACL_TABLES
        assert table not in ACL_READER_TABLES
        assert not re.search(rf"\bGRANT \w+(?: \([^)]*\))? ON TABLE public\.{table}\b", upgrade)


def test_projects_sources_and_documents_get_column_grants_only() -> None:
    """Only the ID and label columns are granted, never the whole table.

    Kills the mutants: a whole-table grant on ``sources`` or ``documents``, and either
    left out of the frozen column map.
    """
    upgrade = _sql("upgrade")

    assert "GRANT SELECT (id, tenant_id) ON TABLE public.projects" in upgrade
    assert "GRANT SELECT (id, project_id, tenant_id) ON TABLE public.sources" in upgrade
    assert (
        "GRANT SELECT (document_id, tenant_id, project_id, source_id, "
        "active_document_version_id) ON TABLE public.documents"
    ) in upgrade
    assert not re.search(r"\bGRANT \w+ ON TABLE public\.(projects|sources|documents)\b", upgrade)
    assert not re.search(r"\bdocument_versions\b", upgrade)


def test_upgrade_grants_only_reads_and_sets_no_password() -> None:
    """Kills the mutants GRANT INSERT, on a table or on columns, to the reader role."""
    statements = _sql("upgrade").upper()

    assert set(_GRANTED_PRIVILEGE.findall(statements)) == {"CONNECT", "USAGE", "SELECT"}
    assert (
        "REVOKE ALL ON TABLE PUBLIC.%I FROM HARBORRAG_SEARCH, HARBORRAG_ACCESS_READ" in statements
    )
    assert not re.search(r"\bLOGIN\b", statements)
    for clause in ("PASSWORD", "ON ALL TABLES", "ON TABLES TO"):
        assert clause not in statements


def test_upgrade_makes_search_sessions_read_only_by_default() -> None:
    """Kills the mutant ``default_transaction_read_only`` missing from the login."""
    statements = _sql("upgrade").upper()

    assert "ALTER ROLE HARBORRAG_SEARCH SET DEFAULT_TRANSACTION_READ_ONLY = ON" in statements


def test_upgrade_removes_role_attributes_and_default_privileges_of_both_roles() -> None:
    """A CREATEROLE migrator may not name SUPERUSER at all, even to turn it off."""
    statements = _sql("upgrade").upper()

    assert not re.search(r"ALTER ROLE HARBORRAG_(SEARCH|ACCESS_READ) NO", statements)
    for column, clause in (
        ("ROLSUPER", "NOSUPERUSER"),
        ("ROLCREATEDB", "NOCREATEDB"),
        ("ROLCREATEROLE", "NOCREATEROLE"),
        ("ROLREPLICATION", "NOREPLICATION"),
        ("ROLBYPASSRLS", "NOBYPASSRLS"),
    ):
        assert f"CASE WHEN {column} THEN '{clause}' END" in statements
    assert "WHERE ROLNAME IN ('HARBORRAG_SEARCH', 'HARBORRAG_ACCESS_READ')" in statements
    assert "REVOKE ALL ON TABLES FROM HARBORRAG_SEARCH, HARBORRAG_ACCESS_READ" in statements
    assert "REVOKE CREATE ON SCHEMA PUBLIC FROM PUBLIC" in statements


def test_downgrade_revokes_the_reader_grants_and_grants_nothing() -> None:
    """The downgrade only revokes, so it can never widen what the reader role holds."""
    statements = _sql("downgrade").upper()

    assert "REVOKE ALL ON TABLE PUBLIC.%I FROM HARBORRAG_ACCESS_READ" in statements
    assert not re.search(r"\bGRANT\b", statements)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migration_does_nothing_on_sqlite(direction: str) -> None:
    """SQLite has no roles or grants, so neither direction emits a statement."""
    op = _RecordingOp("sqlite")

    getattr(_migration(op), direction)()

    assert op.statements == []


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migration_sets_the_lock_timeout_first_on_postgres(direction: str) -> None:
    """Every GRANT and REVOKE waits at most 5 s for a catalog lock."""
    op = _RecordingOp("postgresql")

    getattr(_migration(op), direction)()

    assert op.statements[0] == "SET LOCAL lock_timeout = '5s'"


def test_every_mirrored_table_is_a_control_plane_table() -> None:
    """Every mirrored table and column exists, and every ``acl_`` table is an ACL table."""
    tables = {**Base.metadata.tables, **INGESTION_METADATA.tables}

    assert ACL_READER_TABLES | ACL_TABLES <= set(tables)
    assert {name for name in tables if name.startswith("acl_")} | {"tenants"} == ACL_TABLES
    assert set(ACL_READER_COLUMNS) <= ACL_READER_TABLES
    for table, columns in ACL_READER_COLUMNS.items():
        assert columns <= {column.name for column in tables[table].columns}


def test_migration_creates_the_roles_the_check_names() -> None:
    """The roles the migration creates are the ones the write check and fixtures name."""
    upgrade = _sql("upgrade")

    assert f"CREATE ROLE {ACCESS_READER_ROLE} NOLOGIN" in upgrade
    assert f"CREATE ROLE {ACCESS_SEARCH_LOGIN} NOLOGIN" in upgrade
    assert f"GRANT {ACCESS_READER_ROLE} TO {ACCESS_SEARCH_LOGIN}" in upgrade


class _UnreachableEngine:
    dialect = SimpleNamespace(name="postgresql")

    def connect(self) -> None:
        raise OSError("connection refused")


class _SqliteEngine(_UnreachableEngine):
    dialect = SimpleNamespace(name="sqlite")


@pytest.mark.asyncio
async def test_acl_tables_writable_names_unreachable_database() -> None:
    """Kills the mutant that catches ``SQLAlchemyError`` only, letting ``OSError`` escape."""
    with pytest.raises(HarborUnavailableError, match="grants cannot be read") as caught:
        await acl_tables_writable(_UnreachableEngine())  # type: ignore[arg-type]  # a stand-in engine

    assert isinstance(caught.value.__cause__, OSError)


@pytest.mark.asyncio
async def test_acl_tables_writable_is_empty_on_sqlite_without_connecting() -> None:
    """SQLite has no grants; the stand-in engine fails if the check connects."""
    assert await acl_tables_writable(_SqliteEngine()) == ()  # type: ignore[arg-type]  # a stand-in engine
