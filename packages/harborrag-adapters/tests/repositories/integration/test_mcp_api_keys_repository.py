"""The key adapters over ``acl_api_keys`` in a migrated control-plane database."""

from __future__ import annotations

import os
import shutil
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from harborrag_adapters.repositories.database.control_plane import mcp_api_keys
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.known_tenants import SqlKnownTenants
from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import (
    SqlApiKeyManager,
    SqlApiKeyReader,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.schemas import ProjectRow, SourceRow
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclApiKeyRow,
    AclAuditLogRow,
    AclGroupRow,
    TenantRow,
)
from harborrag_adapters.repositories.database.control_plane.schemas_settings import (
    SettingRevisionRow,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import INGESTION_TASKS
from harborrag_core.contracts.errors import HarborError
from harborrag_core.ports.api_keys import AuthStoreUnavailable
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.context import AccessContext

pytestmark = [pytest.mark.contract, pytest.mark.asyncio]

SessionFactory = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
TENANT = "engineering"
TEAM = "grp_team"
OTHER_TEAM = "grp_other"
PLATFORM = StorageOperationContext.platform("op")
ENGINEERING = StorageOperationContext.for_access(
    AccessContext(principal_id="op", tenant_id="engineering")  # type: ignore[arg-type]
)
OTHER_TENANT = StorageOperationContext.for_access(
    AccessContext(principal_id="op", tenant_id="other")  # type: ignore[arg-type]
)
# Server URL for the PostgreSQL runs; unset, those runs skip and only SQLite is
# exercised. Point it at a disposable server, never a stack's database: its user needs
# CREATEDB and CREATEROLE (the runs skip without them), and migration 0051 creates the
# cluster-wide roles harborrag_mcp_read and harborrag_mcp, sets
# default_transaction_read_only on harborrag_mcp and strips elevated attributes from
# an existing harborrag_mcp. Dropping each scratch database leaves those roles behind.
POSTGRES_URL_ENV = "HARBORRAG_TEST_POSTGRES_URL"
# Serializes migrations across xdist workers. Roles belong to the cluster, so two workers
# migrating their own scratch databases can both find a role missing and race to create
# it. Advisory locks are per database, so the lock is held on the server URL's database,
# which every worker shares.
_MIGRATION_LOCK_KEY = 0x48524D43


def _postgres_server_url() -> str:
    server = os.environ.get(POSTGRES_URL_ENV, "").strip()
    if not server:
        pytest.skip(f"set {POSTGRES_URL_ENV} to run against PostgreSQL")
    return server


@asynccontextmanager
async def _migration_lock(server: str) -> AsyncIterator[None]:
    """Hold the server-wide migration lock on the server URL's database."""

    admin = create_async_engine(server, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(
                sa.text("SELECT pg_advisory_lock(:key)"), {"key": _MIGRATION_LOCK_KEY}
            )
            try:
                yield
            finally:
                await conn.execute(
                    sa.text("SELECT pg_advisory_unlock(:key)"), {"key": _MIGRATION_LOCK_KEY}
                )
    finally:
        await admin.dispose()


@asynccontextmanager
async def _scratch_postgres_dsn(server: str) -> AsyncGenerator[str]:
    """A freshly created database on ``server``, dropped afterwards."""

    name = f"harborrag_test_{uuid4().hex[:12]}"
    admin = create_async_engine(server, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            privileged = await conn.scalar(
                sa.text(
                    "SELECT rolsuper OR (rolcreatedb AND rolcreaterole) "
                    "FROM pg_catalog.pg_roles WHERE rolname = current_user"
                )
            )
            if not privileged:
                pytest.skip(f"the {POSTGRES_URL_ENV} user needs CREATEDB and CREATEROLE")
            await conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
        try:
            yield make_url(server).set(database=name).render_as_string(hide_password=False)
        finally:
            async with admin.connect() as conn:
                await conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def sessions(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[SessionFactory]:
    """Yield sessions on a control database at head, holding a tenant and two groups."""
    async with AsyncExitStack() as stack:
        if request.param == "postgresql":
            server = _postgres_server_url()
            dsn = await stack.enter_async_context(_scratch_postgres_dsn(server))
            async with _migration_lock(server):
                run_migrations(dsn)
        else:
            template = request.getfixturevalue("acl_sqlite_template")
            path = shutil.copyfile(template, tmp_path / "control.db")
            dsn = f"sqlite+aiosqlite:///{path}"
        engine = create_control_plane_engine(dsn)
        stack.push_async_callback(engine.dispose)
        factory = create_session_factory(engine)
        async with factory.begin() as session:
            session.add(TenantRow(tenant_id=TENANT, created_at=NOW))
            await session.flush()
            for group_id in (TEAM, OTHER_TEAM):
                session.add(
                    AclGroupRow(
                        group_id=group_id,
                        tenant_id=TENANT,
                        name=group_id,
                        created_at=NOW,
                        created_by="op",
                    )
                )
        yield factory


async def _add_key(sessions: SessionFactory, key_id: str, **columns: object) -> None:
    """Store a key of ``TEAM`` in ``TENANT``, created at ``NOW`` and valid for a day.

    Its secret hash repeats the key ID, because no two keys may share a hash.
    """
    values: dict[str, object] = {
        "key_id": key_id,
        "tenant_id": TENANT,
        "group_id": TEAM,
        "name": "laptop",
        "secret_hash": (key_id * 3)[:64],
        "environment": "dev",
        "created_at": NOW,
        "created_by": "op@host",
        "expires_at": NOW + timedelta(days=1),
        **columns,
    }
    async with sessions.begin() as session:
        session.add(AclApiKeyRow(**values))


async def test_revoke_is_recorded_once_and_keeps_the_first_reason(sessions: SessionFactory) -> None:
    """A second revocation and an unknown key change nothing; the first revocation stays."""
    manager = SqlApiKeyManager(sessions)
    reader = SqlApiKeyReader(sessions)
    key_id = "0123456789abcdef01234567"
    await _add_key(sessions, key_id)

    assert await manager.revoke(key_id, at=NOW, by="op", reason="laptop lost", context=PLATFORM)
    assert not await manager.revoke(key_id, at=NOW, by="op", reason="again", context=PLATFORM)
    assert not await manager.revoke("f" * 24, at=NOW, by="op", reason="unknown", context=PLATFORM)

    stored = await reader.get_by_key_id(key_id, context=PLATFORM)
    assert stored is not None
    assert (stored.revoked_at, stored.revoked_by, stored.revocation_reason) == (
        NOW,
        "op",
        "laptop lost",
    )
    assert await reader.get_by_key_id("f" * 24, context=PLATFORM) is None


async def test_revoke_by_owner_returns_only_the_keys_it_changed(sessions: SessionFactory) -> None:
    """Only the owner's active keys are revoked, oldest first; the listing is newest first."""
    manager = SqlApiKeyManager(sessions)
    await _add_key(sessions, "a" * 24, created_at=NOW - timedelta(minutes=2))
    await _add_key(sessions, "b" * 24, created_at=NOW - timedelta(minutes=1))
    await _add_key(sessions, "c" * 24, revoked_at=NOW - timedelta(minutes=1))
    await _add_key(sessions, "d" * 24, group_id=OTHER_TEAM)
    await _add_key(
        sessions,
        "e" * 24,
        created_at=NOW - timedelta(days=3),
        expires_at=NOW - timedelta(days=1),
    )

    revoked = await manager.revoke_by_owner(
        TENANT, f"group:{TEAM}", at=NOW, by="op", reason="left team", context=ENGINEERING
    )

    assert revoked == ["a" * 24, "b" * 24]
    listed = await manager.list_for_tenant(TENANT, context=ENGINEERING)
    assert [record.key_id for record in listed] == [
        "c" * 24,
        "d" * 24,
        "b" * 24,
        "a" * 24,
        "e" * 24,
    ]
    assert {record.key_id for record in listed if record.revoked_at is None} == {"d" * 24, "e" * 24}


async def test_a_failed_audit_insert_rolls_back_the_revocation(
    sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revocation whose audit row the database rejects leaves the key active.

    The rejection is a bad write, so it stays an ``IntegrityError`` and is never reported
    as an outage.
    """
    real_audit = mcp_api_keys._audit_revocations

    def broken_audit(
        session: AsyncSession, revoked: list[sa.Row[tuple[str]]], *, at: datetime, by: str
    ) -> None:
        real_audit(session, revoked, at=at, by=by)
        for row in session.new:
            row.action = None  # acl_audit_log.action is NOT NULL

    monkeypatch.setattr(mcp_api_keys, "_audit_revocations", broken_audit)
    key_id = "0123456789abcdef01234567"
    await _add_key(sessions, key_id)

    with pytest.raises(IntegrityError):
        await SqlApiKeyManager(sessions).revoke(
            key_id, at=NOW, by="op", reason="lost", context=PLATFORM
        )

    stored = await SqlApiKeyReader(sessions).get_by_key_id(key_id, context=PLATFORM)
    assert stored is not None and stored.revoked_at is None
    async with sessions() as session:
        assert (await session.scalars(sa.select(AclAuditLogRow))).all() == []


async def test_reader_reports_an_unreachable_store_as_unavailable(tmp_path: Path) -> None:
    """A database without the key table denies, as an outage rather than a bad key."""
    engine = create_control_plane_engine(f"sqlite+aiosqlite:///{tmp_path}/empty.db")
    reader = SqlApiKeyReader(create_session_factory(engine))
    try:
        with pytest.raises(AuthStoreUnavailable):
            await reader.get_by_key_id("0123456789abcdef01234567", context=PLATFORM)
    finally:
        await engine.dispose()


async def test_a_refused_connection_is_reported_as_unavailable() -> None:
    """A refused connection raises ``OSError``, not ``SQLAlchemyError``, and still denies."""
    engine = create_control_plane_engine("postgresql+asyncpg://u:p@127.0.0.1:1/db")
    reader = SqlApiKeyReader(create_session_factory(engine))
    try:
        with pytest.raises(AuthStoreUnavailable):
            await reader.get_by_key_id("0123456789abcdef01234567", context=PLATFORM)
    finally:
        await engine.dispose()


async def test_manager_reports_an_unreachable_store_as_unavailable(tmp_path: Path) -> None:
    """Every manager operation reports an unmigrated or refused store as an outage."""
    for dsn in (
        f"sqlite+aiosqlite:///{tmp_path}/empty.db",
        "postgresql+asyncpg://u:p@127.0.0.1:1/db",
    ):
        engine = create_control_plane_engine(dsn)
        manager = SqlApiKeyManager(create_session_factory(engine))
        try:
            with pytest.raises(AuthStoreUnavailable):
                await manager.revoke(
                    "0123456789abcdef01234567", at=NOW, by="op", reason="r", context=PLATFORM
                )
            with pytest.raises(AuthStoreUnavailable):
                await manager.revoke_by_owner(
                    TENANT, f"group:{TEAM}", at=NOW, by="op", reason="r", context=ENGINEERING
                )
            with pytest.raises(AuthStoreUnavailable):
                await manager.list_for_tenant(TENANT, context=ENGINEERING)
        finally:
            await engine.dispose()


async def test_a_tenant_is_known_once_an_ingestion_task_exists(sessions: SessionFactory) -> None:
    known = SqlKnownTenants(sessions)
    assert not await known.exists("engineering", context=PLATFORM)

    # Any status counts, even a failed first ingestion: the tenant was named.
    async with sessions.begin() as session:
        await session.execute(
            INGESTION_TASKS.insert().values(
                task_id="task-1",
                tenant_id="engineering",
                source_scope_id="scope-1",
                status="FAILED",
                submitted_at=NOW,
                request={},
                summary={},
            )
        )

    assert await known.exists("engineering", context=PLATFORM)
    assert not await known.exists("Engineering", context=PLATFORM)  # ids are exact, not case-folded
    assert not await known.exists("other", context=PLATFORM)


def _project(tenant_id: str) -> ProjectRow:
    return ProjectRow(
        id=f"proj-{tenant_id}",
        tenant_id=tenant_id,
        name="Demo project",
        collection=f"col_{tenant_id}",
        created_at=NOW,
        updated_at=NOW,
    )


def _connection(tenant_id: str, *, project_id: str) -> SourceRow:
    return SourceRow(
        id=f"src-{tenant_id}",
        tenant_id=tenant_id,
        project_id=project_id,
        connection_id="conn-1",
        source_key=f"key-{tenant_id}",
        source_type="local",
        name="Demo connection",
        created_by="op",
        updated_by="op",
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.parametrize("holding", ["project", "connection", "settings revision"])
async def test_a_tenant_is_known_by_what_an_operator_put_in_it(
    sessions: SessionFactory, holding: str
) -> None:
    known = SqlKnownTenants(sessions)
    assert not await known.exists("engineering", context=PLATFORM)

    async with sessions.begin() as session:
        if holding == "project":
            session.add(_project("engineering"))
        elif holding == "connection":
            # fk_sources_project_tenant puts a connection's project in its tenant, so the
            # project alone already makes the tenant known; this case pins the outcome only.
            session.add(_project("engineering"))
            await session.flush()
            session.add(_connection("engineering", project_id="proj-engineering"))
        else:
            session.add(
                SettingRevisionRow(
                    tenant_id="engineering",
                    revision=1,
                    source="api",
                    created_by="op",
                    created_at=NOW,
                    changes_json=[],
                )
            )

    assert await known.exists("engineering", context=PLATFORM)
    assert not await known.exists("other", context=PLATFORM)


async def test_a_tenant_stays_known_after_its_ingestions_are_purged(
    sessions: SessionFactory,
) -> None:
    known = SqlKnownTenants(sessions)
    async with sessions.begin() as session:
        session.add(_project("engineering"))
        await session.execute(
            INGESTION_TASKS.insert().values(
                task_id="task-1",
                tenant_id="engineering",
                source_scope_id="scope-1",
                status="COMPLETED",
                submitted_at=NOW,
                request={},
                summary={},
            )
        )
    # Purging a connection deletes its tasks; the tenant's project remains.
    async with sessions.begin() as session:
        await session.execute(
            sa.delete(INGESTION_TASKS).where(INGESTION_TASKS.c.tenant_id == "engineering")
        )

    assert await known.exists("engineering", context=PLATFORM)


async def test_repositories_refuse_a_context_of_the_wrong_scope(sessions: SessionFactory) -> None:
    manager = SqlApiKeyManager(sessions)
    reader = SqlApiKeyReader(sessions)
    key_id = "0123456789abcdef01234567"
    await _add_key(sessions, key_id)

    # Lookups and revocation by key id are global: a tenant's context is not enough.
    with pytest.raises(HarborError):
        await reader.get_by_key_id(key_id, context=ENGINEERING)
    with pytest.raises(HarborError):
        await manager.get_by_key_id(key_id, context=ENGINEERING)
    with pytest.raises(HarborError):
        await manager.revoke(key_id, at=NOW, by="op", reason="r", context=ENGINEERING)
    with pytest.raises(HarborError):
        await SqlKnownTenants(sessions).exists("engineering", context=ENGINEERING)
    # Tenant-bound operations need exactly that tenant, not another and not platform.
    for wrong in (OTHER_TENANT, PLATFORM):
        with pytest.raises(HarborError):
            await manager.list_for_tenant("engineering", context=wrong)
        with pytest.raises(HarborError):
            await manager.revoke_by_owner(
                TENANT, f"group:{TEAM}", at=NOW, by="op", reason="r", context=wrong
            )

    stored = await reader.get_by_key_id(key_id, context=PLATFORM)
    assert stored is not None and stored.revoked_at is None  # nothing slipped through
