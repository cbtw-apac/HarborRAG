"""The permission lookups' engine: autocommit, never pinged, and bounded on PostgreSQL.

The statement counter sees neither a BEGIN, a pool-return ROLLBACK, a pre-ping nor a
prepare. These tests pin that none of them happens per lookup, so once a pooled
connection has prepared a lookup's statement, the lookup is one network round trip.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import timedelta

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.pool import QueuePool

from harborrag_adapters.repositories.database.control_plane.engine import (
    ACCESS_POOL_RECYCLE_SECONDS,
    create_access_engine,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
)
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, ProjectId, SourceId, TenantId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.canary_corpus import TENANT_A

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

LOOKUP_TIMEOUT = timedelta(seconds=5)


@pytest.mark.unit
@pytest.mark.parametrize(
    "dsn",
    ["postgresql+asyncpg://acl:unused@127.0.0.1:1/acl", "sqlite+aiosqlite:///unused.db"],
    ids=["postgresql", "sqlite"],
)
async def test_access_engine_runs_every_lookup_in_autocommit(dsn: str) -> None:
    """No BEGIN or ROLLBACK round trip surrounds a lookup's one statement.

    Kills the mutant that drops ``isolation_level="AUTOCOMMIT"`` from the engine.
    """
    engine = create_access_engine(dsn, lookup_timeout=LOOKUP_TIMEOUT)
    try:
        options = engine.get_execution_options()
    finally:
        await engine.dispose()

    assert options.get("isolation_level") == "AUTOCOMMIT"


@pytest.mark.unit
async def test_access_engine_replaces_an_old_pooled_connection() -> None:
    """A pooled PostgreSQL connection is replaced once it is older than the recycle age.

    Kills the mutant that drops ``pool_recycle``: connections would stay pooled without
    limit, and after a failover each stale one fails a lookup.
    """
    engine = create_access_engine(
        "postgresql+asyncpg://acl:unused@127.0.0.1:1/acl", lookup_timeout=LOOKUP_TIMEOUT
    )
    try:
        pool = engine.sync_engine.pool
    finally:
        await engine.dispose()

    assert isinstance(pool, QueuePool)
    assert pool._recycle == ACCESS_POOL_RECYCLE_SECONDS == 1800


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_access_engine_never_pings_a_pooled_connection(
    acl_postgres_url: sa.URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lookups reuse one pooled connection without pinging it first.

    Kills the mutant ``pool_pre_ping=True``, whose ping on each checkout is a round trip
    the statement counter cannot see.
    """
    engine = create_access_engine(
        acl_postgres_url.render_as_string(hide_password=False), lookup_timeout=LOOKUP_TIMEOUT
    )
    dialect = engine.sync_engine.dialect
    pings: list[object] = []
    ping = dialect.do_ping

    def counting_ping(dbapi_connection: DBAPIConnection) -> bool:
        """Record the ping, then ping as the dialect would."""
        pings.append(dbapi_connection)
        return ping(dbapi_connection)

    monkeypatch.setattr(dialect, "do_ping", counting_ping)
    reader = SqlPermissionReader(engine, timeout=LOOKUP_TIMEOUT)
    try:
        for _ in range(3):
            assert (await reader.locate(TenantId(TENANT_A), Narrowing())).tenant_exists is False
        pool = engine.sync_engine.pool
        assert isinstance(pool, QueuePool)
        pooled = pool.checkedin()
    finally:
        await engine.dispose()

    assert pooled == 1
    assert pings == []


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_access_engine_sets_statement_timeout_and_read_only(acl_postgres_url: sa.URL) -> None:
    """Every session gets the lookup timeout and a read-only default, whatever the login.

    The owner login has neither by default, so both come from the engine. Kills the
    mutants: ``statement_timeout`` missing from ``server_settings``, and
    ``default_transaction_read_only`` missing from them.
    """
    engine = create_access_engine(
        acl_postgres_url.render_as_string(hide_password=False),
        lookup_timeout=timedelta(milliseconds=1500),
    )
    try:
        async with engine.connect() as connection:
            statement_timeout = await connection.scalar(sa.text("SHOW statement_timeout"))
            read_only = await connection.scalar(sa.text("SHOW default_transaction_read_only"))
    finally:
        await engine.dispose()

    assert statement_timeout == "1500ms"
    assert read_only == "on"


def _narrowing(size: int) -> Narrowing:
    """Return a narrowing that names ``size`` unknown projects and as many sources."""
    return Narrowing(
        project_ids=frozenset(ProjectId(f"prj_{number}") for number in range(size)),
        source_ids=frozenset(SourceId(f"src_{number}") for number in range(size)),
    )


def _document_ids(size: int) -> Collection[DocumentId]:
    """Return ``size`` unknown document IDs."""
    return [DocumentId(f"doc_{number}") for number in range(size)]


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_lookups_prepare_each_statement_once_at_any_list_size(
    acl_postgres_url: sa.URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``locate`` and ``document_facts`` keep one SQL text whatever the number of IDs.

    So a pooled connection prepares each once, and a new list size costs no extra round
    trip and no slot in asyncpg's statement cache. Kills the mutant that matches IDs with
    an expanding IN on PostgreSQL, which makes a new SQL text for every list size.
    """
    prepared: list[str] = []
    prepare = asyncpg.connection.Connection.prepare

    async def counting_prepare(
        connection: object, query: str, *args: object, **kwargs: object
    ) -> object:
        """Record the query, then prepare it as asyncpg would."""
        prepared.append(query)
        return await prepare(connection, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "prepare", counting_prepare)
    engine = create_access_engine(
        acl_postgres_url.render_as_string(hide_password=False), lookup_timeout=LOOKUP_TIMEOUT
    )
    reader = SqlPermissionReader(engine, timeout=LOOKUP_TIMEOUT)
    try:
        await reader.load_key(ApiKeyId("0" * 24))
        warm_up = len(prepared)
        for size in (1, 7, 8, 999, 1000):
            await reader.document_facts(_document_ids(size))
            await reader.locate(TenantId(TENANT_A), _narrowing(size))
        pool = engine.sync_engine.pool
        assert isinstance(pool, QueuePool)
        pooled = pool.checkedin()
    finally:
        await engine.dispose()

    assert warm_up >= 1
    assert pooled == 1
    assert len(prepared[warm_up:]) == 2
