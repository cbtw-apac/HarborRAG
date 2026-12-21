"""The key adapters over ``acl_api_keys`` in a migrated control-plane database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import (
    SqlApiKeyManager,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclApiKeyRow,
    AclGroupRow,
    TenantRow,
)
from harborrag_core.ports.api_keys import AuthStoreUnavailable

pytestmark = [pytest.mark.contract, pytest.mark.asyncio]

SessionFactory = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
TENANT = "engineering"
TEAM = "grp_team"
OTHER_TEAM = "grp_other"


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[SessionFactory]:
    """Yield sessions on a SQLite control database at head, holding a tenant and two groups."""
    dsn = f"sqlite+aiosqlite:///{tmp_path}/control.db"
    run_migrations(dsn)
    engine = create_control_plane_engine(dsn)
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
    await engine.dispose()


async def _add_key(sessions: SessionFactory, key_id: str, **columns: object) -> None:
    """Store a key of ``TEAM`` in ``TENANT``, created at ``NOW`` and valid for a day."""
    values: dict[str, object] = {
        "key_id": key_id,
        "tenant_id": TENANT,
        "group_id": TEAM,
        "name": "laptop",
        "secret_hash": "a" * 64,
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
    key_id = "0123456789abcdef01234567"
    await _add_key(sessions, key_id)

    assert await manager.revoke(key_id, at=NOW, by="op", reason="laptop lost")
    assert not await manager.revoke(key_id, at=NOW, by="op", reason="again")
    assert not await manager.revoke("f" * 24, at=NOW, by="op", reason="unknown")

    stored = await manager.get_by_key_id(key_id)
    assert stored is not None
    assert (stored.revoked_at, stored.revoked_by, stored.revocation_reason) == (
        NOW,
        "op",
        "laptop lost",
    )
    assert await manager.get_by_key_id("f" * 24) is None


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
        TENANT, f"group:{TEAM}", at=NOW, by="op", reason="left team"
    )

    assert revoked == ["a" * 24, "b" * 24]
    listed = await manager.list_for_tenant(TENANT)
    assert [record.key_id for record in listed] == [
        "c" * 24,
        "d" * 24,
        "b" * 24,
        "a" * 24,
        "e" * 24,
    ]
    assert {record.key_id for record in listed if record.revoked_at is None} == {"d" * 24, "e" * 24}


async def test_lookup_reports_an_unreachable_store_as_unavailable(tmp_path: Path) -> None:
    """A database without the key table is an outage, never an unknown key.

    Kills the mutant: a failed lookup answered ``None``, which ``auth keys revoke`` would
    report as ``not_found``.
    """
    engine = create_control_plane_engine(f"sqlite+aiosqlite:///{tmp_path}/empty.db")
    manager = SqlApiKeyManager(create_session_factory(engine))
    try:
        with pytest.raises(AuthStoreUnavailable):
            await manager.get_by_key_id("0123456789abcdef01234567")
    finally:
        await engine.dispose()


async def test_a_refused_connection_is_reported_as_unavailable() -> None:
    """A refused connection raises ``OSError``, not ``SQLAlchemyError``, and is an outage."""
    engine = create_control_plane_engine("postgresql+asyncpg://u:p@127.0.0.1:1/db")
    manager = SqlApiKeyManager(create_session_factory(engine))
    try:
        with pytest.raises(AuthStoreUnavailable):
            await manager.get_by_key_id("0123456789abcdef01234567")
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
                await manager.revoke("0123456789abcdef01234567", at=NOW, by="op", reason="r")
            with pytest.raises(AuthStoreUnavailable):
                await manager.revoke_by_owner(TENANT, f"group:{TEAM}", at=NOW, by="op", reason="r")
            with pytest.raises(AuthStoreUnavailable):
                await manager.list_for_tenant(TENANT)
        finally:
            await engine.dispose()
