"""The bootstrap operations create a tenant's first admin on a migrated control database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborValidationError,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_admin import IssuedKey
from harborrag_core.security.access_rules import Action
from harborrag_core.security.context import ScopeCoverage
from harborrag_engine.security import AccessRequest, BootstrapRequest
from harborrag_runtime.composition.access import open_access_admin, open_access_resources
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.security import access_operations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "CANARY-CBTW"
OPERATOR = "ops@example.com"


@pytest.fixture
def settings(tmp_path: Path) -> RuntimeSettings:
    """Dev settings on a freshly migrated SQLite control database."""
    dsn = f"sqlite+aiosqlite:///{tmp_path}/control.db"
    run_migrations(dsn)
    return RuntimeSettings(env="dev", control_db_url=dsn)


@pytest_asyncio.fixture
async def engine(settings: RuntimeSettings) -> AsyncIterator[AsyncEngine]:
    """A plain engine on the same database, to read what the operations wrote."""
    reading = create_async_engine(settings.control_db_url.get_secret_value())
    yield reading
    await reading.dispose()


def _request(
    *, email: str = "Admin.User@Example.com", operator: str = OPERATOR
) -> BootstrapRequest:
    return BootstrapRequest(
        tenant_id=TenantId(TENANT),
        email=email,
        display_name="Admin User",
        operator=operator,
        key_name="admin",
        lifetime=timedelta(days=1),
    )


async def _deliver_nowhere(issued: IssuedKey) -> None:
    """Accept the key and keep it nowhere; the tests read it from the result."""


async def _audit_actions(engine: AsyncEngine) -> list[tuple[str, str]]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            sa.text("SELECT action, actor FROM acl_audit_log ORDER BY audit_id")
        )
        return [(row.action, row.actor) for row in rows]


@pytest.mark.asyncio
async def test_bootstrap_key_authenticates_as_tenant_admin(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """Mutant killed: bootstrap grants the admin group less than the whole tenant."""
    result = await access_operations.bootstrap_admin(settings, _request(), deliver=_deliver_nowhere)

    resources = open_access_resources(settings)
    try:
        access = await resources.service.context_for_key(result.key.raw_key)
        context = await resources.service.check_request(access, AccessRequest(Action.MANAGE_ACCESS))
    finally:
        await resources.aclose()
    assert context.scope is not None and context.scope.coverage is ScopeCoverage.TENANT
    assert str(access.caller.tenant_id) == TENANT
    assert await _audit_actions(engine) == [("tenant.bootstrapped", f"system:bootstrap:{OPERATOR}")]


@pytest.mark.asyncio
async def test_second_bootstrap_of_a_tenant_is_refused_and_writes_nothing(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """Mutant killed: a second bootstrap adds another admin to a tenant that has one."""
    await access_operations.bootstrap_admin(settings, _request(), deliver=_deliver_nowhere)
    before = await _audit_actions(engine)

    with pytest.raises(HarborAlreadyExistsError):
        await access_operations.bootstrap_admin(
            settings, _request(email="second@example.com"), deliver=_deliver_nowhere
        )

    assert await _audit_actions(engine) == before
    async with engine.connect() as connection:
        keys = (await connection.execute(sa.text("SELECT COUNT(*) FROM acl_api_keys"))).scalar_one()
    assert keys == 1


@pytest.mark.asyncio
async def test_invalid_request_is_refused_before_any_write(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """Mutant killed: an over-long operator name reaches the 160-character audit column."""
    with pytest.raises(HarborValidationError):
        await access_operations.bootstrap_admin(
            settings, _request(operator="o" * 144), deliver=_deliver_nowhere
        )

    assert await _audit_actions(engine) == []


@pytest.mark.asyncio
async def test_failed_delivery_writes_nothing_and_a_retry_succeeds(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """Mutant killed: the bootstrap commits before it delivers, so the retry is refused."""
    failure = OSError("disk full")

    async def refuse(issued: IssuedKey) -> None:
        raise failure

    with pytest.raises(OSError) as raised:
        await access_operations.bootstrap_admin(settings, _request(), deliver=refuse)

    assert raised.value is failure
    assert await _audit_actions(engine) == []
    await access_operations.bootstrap_admin(settings, _request(), deliver=_deliver_nowhere)


@pytest.mark.asyncio
async def test_open_access_admin_writes_through_the_owner_login(
    settings: RuntimeSettings,
) -> None:
    """The admin service writes on the control login; its read-only twin exists only on PostgreSQL."""
    seen: list[str] = []
    resources = open_access_admin(settings, forget_key=lambda key_id: seen.append(str(key_id)))
    try:
        result = await resources.service.bootstrap_admin(_request(), deliver=_deliver_nowhere)
    finally:
        await resources.aclose()

    assert result.key.key_id and seen == []
