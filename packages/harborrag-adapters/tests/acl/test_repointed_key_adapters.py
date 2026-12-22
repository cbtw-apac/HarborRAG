"""The key manager reads and revokes ``acl_api_keys``, and a migrated key keeps its old owner.

Servers check keys through the access service, so the tests that a key acts for its old
owner, or stops working once revoked, resolve it there.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import (
    SqlApiKeyManager,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
)
from harborrag_adapters.repositories.database.control_plane.schemas import ActivityRow
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclApiKeyRow,
    AclAuditLogRow,
    AclGroupRow,
)
from harborrag_app.operations.principal import principal_for
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.schemas.ids import ApiKeyId, TenantId, new_group_id
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.access_admin import AuditAction
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    TENANT_A,
    TENANT_B,
)
from harborrag_core.security.context import AccessContext
from harborrag_core.security.grants import CallerAccess
from harborrag_core.testing.access_fakes import KEY_LIFETIME
from harborrag_engine.security import (
    AccessAdminOptions,
    AccessAdminService,
    AccessService,
    AccessServiceOptions,
)

from .conftest import SQL_WORLD_BACKENDS, WorldBackend
from .sql_world import SqlCanaryWorld

pytestmark = pytest.mark.acl

ON_SQL_WORLDS = pytest.mark.parametrize("world_backend", SQL_WORLD_BACKENDS, indirect=True)
"""Run a test on the canary corpus in SQLite (``contract``) and PostgreSQL (``integration``)."""

AT = CANARY_ISSUED_AT + timedelta(days=1)
"""A moment inside every canary key's 90-day lifetime."""
OPERATOR = "ops@example.com"
PLATFORM = StorageOperationContext.platform(OPERATOR)
"""The context of every operation that names a key by its ID alone."""
LEGACY_OWNER = "user-alex"
MIGRATION_ACTOR = "system:migration:0055"
LOOKUP_TIMEOUT = timedelta(seconds=5)


def _in_tenant(tenant_id: str) -> StorageOperationContext:
    """Return the context of an operation on one tenant's keys."""
    return StorageOperationContext.for_access(
        AccessContext(principal_id=OPERATOR, tenant_id=TenantId(tenant_id))
    )


@dataclass(frozen=True)
class _KeyWorld:
    """The canary corpus with the key manager on the owner's engine.

    Attributes:
        canary: The seeded corpus.
        owner: Engine with write access to the corpus database.
        manager: The key manager under test.
    """

    canary: SqlCanaryWorld
    owner: AsyncEngine
    manager: SqlApiKeyManager

    def access(self) -> AccessService:
        """Return a new dev access service over the owner's engine, its clock at ``AT``.

        Each one starts with an empty cache, so it reads every key's row afresh.
        """
        return AccessService(
            SqlPermissionReader(self.owner, timeout=LOOKUP_TIMEOUT),
            AccessServiceOptions(environment="dev"),
            clock=lambda: AT,
        )


@dataclass(frozen=True)
class _MigratedKey:
    """A key stored as migration 0055 leaves one.

    Attributes:
        key_id: ID of the key.
        raw_key: The whole key, as its holder presents it.
        group_id: The service group 0055 put the key in.
    """

    key_id: str
    raw_key: str
    group_id: str


@pytest_asyncio.fixture
async def key_world(world_backend: WorldBackend | None) -> AsyncIterator[_KeyWorld]:
    """Yield the canary corpus with the key adapters on the owner's engine."""
    assert world_backend is not None
    owner = create_control_plane_engine(
        world_backend.owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        canary = await SqlCanaryWorld.seed(
            owner, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
        )
        yield _KeyWorld(canary, owner, SqlApiKeyManager(create_session_factory(owner)))
    finally:
        await owner.dispose()


async def _add_migrated_key(owner: AsyncEngine, tenant_id: str, legacy_owner: str) -> _MigratedKey:
    """Store a key in a group of its own with its old owner, as migration 0055 does."""
    issued = generate_key("dev")
    group_id = new_group_id()
    async with owner.begin() as connection:
        await connection.execute(
            sa.insert(AclGroupRow).values(
                group_id=group_id,
                tenant_id=tenant_id,
                name=f"mcp-{legacy_owner}",
                created_at=CANARY_ISSUED_AT,
                created_by=MIGRATION_ACTOR,
            )
        )
        await connection.execute(
            sa.insert(AclApiKeyRow).values(
                key_id=issued.key_id,
                tenant_id=tenant_id,
                group_id=group_id,
                name=f"{legacy_owner}-laptop",
                secret_hash=issued.secret_hash,
                environment="dev",
                created_at=CANARY_ISSUED_AT,
                created_by=OPERATOR,
                expires_at=CANARY_ISSUED_AT + KEY_LIFETIME,
                legacy_owner=legacy_owner,
            )
        )
    return _MigratedKey(issued.key_id, issued.raw_key, group_id)


async def _audit_rows(owner: AsyncEngine) -> list[tuple[object, ...]]:
    """Return every audit row without its ID, oldest first."""
    statement = sa.select(
        AclAuditLogRow.occurred_at,
        AclAuditLogRow.tenant_id,
        AclAuditLogRow.actor,
        AclAuditLogRow.actor_key_id,
        AclAuditLogRow.action,
        AclAuditLogRow.target_kind,
        AclAuditLogRow.target_id,
        AclAuditLogRow.details,
    ).order_by(AclAuditLogRow.audit_id)
    async with owner.connect() as connection:
        return [tuple(row) for row in await connection.execute(statement)]


async def _activity_rows(owner: AsyncEngine) -> int:
    """Return how many rows the ``activity`` table holds."""
    async with owner.connect() as connection:
        count = await connection.scalar(sa.select(sa.func.count()).select_from(ActivityRow))
    return int(count or 0)


@ON_SQL_WORLDS
@pytest.mark.asyncio
async def test_manager_reads_acl_api_keys_owner_as_principal(key_world: _KeyWorld) -> None:
    """A personal key's owner is ``user:<id>``, a service key's ``group:<id>``.

    Kills the mutants: the owner read from the wrong owner column, which gives a service
    key ``user:None``; and the owner left bare, without its ``user:`` or ``group:`` prefix.
    """
    world = key_world.canary
    personal = await key_world.manager.get_by_key_id(world.key_id("hr.user"), context=PLATFORM)
    service = await key_world.manager.get_by_key_id(
        world.key_id("workflow.service"), context=PLATFORM
    )
    records = await key_world.manager.list_for_tenant(TENANT_A, context=_in_tenant(TENANT_A))
    listed = {record.key_id: record for record in records}

    assert personal is not None
    assert service is not None
    assert personal.owner == f"user:{world.user_id('hr.user')}"
    assert service.owner == f"group:{world.group_id('Workflow-Service')}"
    assert (personal.tenant_id, personal.name, personal.environment) == (TENANT_A, "hr.user", "dev")
    assert listed[personal.key_id] == personal
    assert listed[service.key_id] == service


@ON_SQL_WORLDS
@pytest.mark.asyncio
async def test_migrated_key_keeps_its_owner(key_world: _KeyWorld) -> None:
    """A migrated key acts as ``user-alex``, so its conversations stay its own.

    The API and the MCP server both check keys through the access service, whose HTTP
    principal is checked here; ``test_acl_key_check.py`` covers the MCP path. Kills the
    mutants: ``legacy_owner`` ignored by the access store's key read, or by the manager's
    lookup, which makes the key act as ``group:<id>`` and orphans the
    conversations ``user-alex`` owns.
    """
    migrated = await _add_migrated_key(key_world.owner, TENANT_A, LEGACY_OWNER)

    access = await key_world.access().context_for_key(migrated.raw_key)
    stored = await key_world.manager.get_by_key_id(migrated.key_id, context=PLATFORM)

    assert (access.key_id, access.caller.tenant_id, access.legacy_owner) == (
        migrated.key_id,
        TENANT_A,
        LEGACY_OWNER,
    )
    assert principal_for(access, TenantId(TENANT_A)).user_id == LEGACY_OWNER
    assert stored is not None
    assert stored.owner == LEGACY_OWNER


@ON_SQL_WORLDS
@pytest.mark.asyncio
async def test_rotated_migrated_key_still_acts_for_its_old_owner(key_world: _KeyWorld) -> None:
    """An admin's rotation of a moved key gives a key that still acts as ``user-alex``.

    The rotation runs through the admin service over the SQL store, as an admin route
    will. Kills the mutants: ``legacy_owner`` dropped by ``rotate_key``, or by the store's
    key insert or key read, which makes the new key act as ``group:<id>`` and orphans
    the conversations ``user-alex`` owns.
    """
    migrated = await _add_migrated_key(key_world.owner, TENANT_A, LEGACY_OWNER)
    reader = SqlPermissionReader(key_world.owner, timeout=timedelta(seconds=5))
    admin = AccessAdminService(
        reader,
        SqlAccessAdminStore(create_session_factory(key_world.owner)),
        AccessAdminOptions(environment="dev"),
        forget_key=lambda key_id: None,
        clock=lambda: AT,
    )
    loaded = await reader.load_key(key_world.canary.key_id("acl.admin"))
    assert loaded is not None
    actor = CallerAccess(
        loaded.caller, loaded.key_id, loaded.group_ids, loaded.grants, loaded.expires_at
    )

    rotated = await admin.rotate_key(
        actor,
        key_id=ApiKeyId(migrated.key_id),
        grace=timedelta(hours=1),
        lifetime=timedelta(days=7),
    )

    resolved = await key_world.access().context_for_key(rotated.raw_key)
    assert (resolved.key_id, resolved.legacy_owner) == (rotated.key_id, LEGACY_OWNER)


@ON_SQL_WORLDS
@pytest.mark.asyncio
async def test_revoke_writes_one_acl_audit_row_and_no_activity_row(key_world: _KeyWorld) -> None:
    """A revocation writes one ``key.revoked`` row by ``system:cli`` naming the operator only.

    A second revocation of the same key changes nothing and writes nothing. Kills the
    mutants: the audit still written to ``activity``; a row written on the repeated
    revocation; and the reason, a free text, copied into the details.
    """
    key_id = key_world.canary.key_id("hr.user")

    first = await key_world.manager.revoke(
        key_id, at=AT, by=OPERATOR, reason="laptop lost", context=PLATFORM
    )
    second = await key_world.manager.revoke(
        key_id, at=AT, by="other@example.com", reason="again", context=PLATFORM
    )
    stored = await key_world.manager.get_by_key_id(key_id, context=PLATFORM)

    assert (first, second) == (True, False)
    assert await _audit_rows(key_world.owner) == [
        (
            AT,
            TENANT_A,
            "system:cli",
            None,
            AuditAction.KEY_REVOKED.value,
            "key",
            key_id,
            {"operator": OPERATOR},
        )
    ]
    assert await _activity_rows(key_world.owner) == 0
    assert stored is not None
    assert (stored.revoked_at, stored.revoked_by, stored.revocation_reason) == (
        AT,
        OPERATOR,
        "laptop lost",
    )


@ON_SQL_WORLDS
@pytest.mark.asyncio
async def test_revoke_by_owner_parses_the_principal(key_world: _KeyWorld) -> None:
    """``user:<id>`` and ``group:<id>`` pick the owner columns, any other owner a migrated key's.

    Each selector reaches only the active keys of its own tenant. Kills the mutants: every
    owner compared with ``legacy_owner``, which revokes nothing for ``user:`` or
    ``group:``; ``group:<id>`` compared with ``user_id``; ``legacy_owner`` ignored; and the
    tenant filter dropped, which revokes the other tenant's ``user-alex`` key or the
    TENANT-B user's key.
    """
    world = key_world.canary
    alex = await _add_migrated_key(key_world.owner, TENANT_A, LEGACY_OWNER)
    other_tenant_alex = await _add_migrated_key(key_world.owner, TENANT_B, LEGACY_OWNER)

    async def revoke(tenant_id: str, owner: str) -> list[str]:
        return await key_world.manager.revoke_by_owner(
            tenant_id,
            owner,
            at=AT,
            by=OPERATOR,
            reason="left the team",
            context=_in_tenant(tenant_id),
        )

    by_group = await revoke(TENANT_A, f"group:{world.group_id('Workflow-Service')}")
    by_user = await revoke(TENANT_A, f"user:{world.user_id('hr.user')}")
    by_legacy_owner = await revoke(TENANT_A, LEGACY_OWNER)
    unmatched = [
        await revoke(TENANT_A, owner)
        for owner in (
            "user-nobody",
            f"group:{new_group_id()}",
            f"user:{world.user_id('tenantb.user')}",
        )
    ]
    active = {
        record.key_id
        for tenant_id in (TENANT_A, TENANT_B)
        for record in await key_world.manager.list_for_tenant(
            tenant_id, context=_in_tenant(tenant_id)
        )
        if record.revoked_at is None
    }

    assert by_group == [world.key_id("workflow.service")]
    assert by_user == [world.key_id("hr.user")]
    assert by_legacy_owner == [alex.key_id]
    assert unmatched == [[], [], []]
    assert active == {
        world.key_id("eng.user"),
        world.key_id("acl.admin"),
        world.key_id("nogroup.user"),
        world.key_id("tenantb.user"),
        other_tenant_alex.key_id,
    }


@ON_SQL_WORLDS
@pytest.mark.asyncio
async def test_revoke_by_group_includes_the_keys_moved_into_it(key_world: _KeyWorld) -> None:
    """``group:<id>`` of a group that 0055 created revokes the keys it moved there.

    Kills the mutant: ``group:<id>`` matching only keys without a ``legacy_owner``, which
    leaves every moved key of an offboarded group working.
    """
    moved = await _add_migrated_key(key_world.owner, TENANT_A, LEGACY_OWNER)

    revoked = await key_world.manager.revoke_by_owner(
        TENANT_A,
        f"group:{moved.group_id}",
        at=AT,
        by=OPERATOR,
        reason="left the team",
        context=_in_tenant(TENANT_A),
    )
    stored = await key_world.manager.get_by_key_id(moved.key_id, context=PLATFORM)

    assert revoked == [moved.key_id]
    assert stored is not None
    assert (stored.owner, stored.revoked_at) == (LEGACY_OWNER, AT)


@ON_SQL_WORLDS
@pytest.mark.asyncio
async def test_a_key_the_cli_revokes_is_refused_by_the_access_service(
    key_world: _KeyWorld,
) -> None:
    """A key the operator CLI revokes no longer resolves for a server checking it afresh.

    Kills the mutant: a revocation written where the access store does not read it, which
    keeps the key working.
    """
    world = key_world.canary
    raw_key = world.raw_keys["eng.user"]

    accepted = await key_world.access().context_for_key(raw_key)
    await key_world.manager.revoke(
        world.key_id("eng.user"), at=AT, by=OPERATOR, reason="laptop lost", context=PLATFORM
    )

    assert accepted.caller.principal_id == f"user:{world.user_id('eng.user')}"
    with pytest.raises(HarborAuthError):
        await key_world.access().context_for_key(raw_key)
