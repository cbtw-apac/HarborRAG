"""Key revocation rules, exercised with an in-memory port."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.ports.api_keys import ApiKeyRecord
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.context import PLATFORM_TENANT_ID
from harborrag_engine.security import ApiKeyManagementService, ApiKeyPolicyError, KeyNotFound

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


class FakeStore:
    """Implements the manager port over a dict; records every storage context."""

    def __init__(self) -> None:
        self.records: dict[str, ApiKeyRecord] = {}
        self.contexts: list[tuple[str, StorageOperationContext]] = []

    async def get_by_key_id(
        self, key_id: str, *, context: StorageOperationContext
    ) -> ApiKeyRecord | None:
        """Return the stored key, or ``None``."""
        self.contexts.append(("get_by_key_id", context))
        return self.records.get(key_id)

    async def revoke(
        self, key_id: str, *, at: datetime, by: str, reason: str, context: StorageOperationContext
    ) -> bool:
        """Revoke an active key, returning ``False`` when it is unknown or already revoked."""
        self.contexts.append(("revoke", context))
        record = self.records.get(key_id)
        if record is None or record.revoked_at is not None:
            return False
        self.records[key_id] = replace(
            record, revoked_at=at, revoked_by=by, revocation_reason=reason
        )
        return True

    async def revoke_by_owner(  # noqa: PLR0913 - the tenant, owner, audit fields and the storage context
        self,
        tenant_id: str,
        owner: str,
        *,
        at: datetime,
        by: str,
        reason: str,
        context: StorageOperationContext,
    ) -> list[str]:
        """Revoke the owner's active keys in the tenant, as the SQL adapter does."""
        self.contexts.append(("revoke_by_owner", context))
        revoked = []
        for key_id, record in self.records.items():
            if (
                (record.tenant_id, record.owner) == (tenant_id, owner)
                and record.revoked_at is None
                and record.expires_at > at
            ):
                await self.revoke(key_id, at=at, by=by, reason=reason, context=context)
                revoked.append(key_id)
        return revoked

    async def list_for_tenant(
        self, tenant_id: str, *, context: StorageOperationContext
    ) -> list[ApiKeyRecord]:
        """Return the tenant's keys."""
        self.contexts.append(("list_for_tenant", context))
        return [r for r in self.records.values() if r.tenant_id == tenant_id]


def _issued(store: FakeStore, **overrides: object) -> ApiKeyRecord:
    """Store a new prod key, changed by ``overrides``, and return its record."""
    new = generate_key("prod")
    record = ApiKeyRecord(
        key_id=new.key_id,
        tenant_id="engineering",
        owner="user-demo",
        name="laptop",
        secret_hash=new.secret_hash,
        environment="prod",
        created_at=NOW - timedelta(days=1),
        created_by="operator@host",
        expires_at=NOW + timedelta(days=30),
    )
    record = replace(record, **overrides)  # type: ignore[arg-type]
    store.records[record.key_id] = record
    return record


@pytest.fixture
def store() -> FakeStore:
    """An empty in-memory key store."""
    return FakeStore()


@pytest.fixture
def management(store: FakeStore) -> ApiKeyManagementService:
    """A prod management service over ``store``, its clock stopped at ``NOW``."""
    return ApiKeyManagementService(store, environment="prod", clock=lambda: NOW)


@pytest.mark.asyncio
async def test_revoke_requires_a_reason_and_is_idempotent(
    store: FakeStore, management: ApiKeyManagementService
) -> None:
    """A blank reason is refused, and a second revocation keeps the first reason."""
    record = _issued(store)

    for empty in ("", "  "):
        with pytest.raises(ApiKeyPolicyError, match="reason"):
            await management.revoke_key(operator="op", key_id=record.key_id, reason=empty)

    assert await management.revoke_key(operator="op", key_id=record.key_id, reason="lost")
    assert not await management.revoke_key(operator="op", key_id=record.key_id, reason="again")
    assert store.records[record.key_id].revocation_reason == "lost"


@pytest.mark.asyncio
async def test_revoke_of_an_unknown_key_id_is_not_reported_as_already_revoked(
    store, management
) -> None:
    """An unknown key ID raises its own error, which does not echo the ID."""
    unknown = "0" * 24

    with pytest.raises(KeyNotFound) as raised:
        await management.revoke_key(operator="op", key_id=unknown, reason="typo")

    assert unknown not in str(raised.value)


@pytest.mark.asyncio
async def test_revoke_owner_only_touches_that_owners_active_keys(store, management) -> None:
    """Revoking an owner leaves other owners' keys and earlier revocations alone."""
    a = _issued(store)
    b = _issued(store)
    already = _issued(store, revoked_at=NOW - timedelta(days=1), revocation_reason="old")
    other = _issued(store, owner="user-other")

    revoked = await management.revoke_owner(
        operator="op", tenant_id="engineering", owner="user-demo", reason="left"
    )

    assert set(revoked) == {a.key_id, b.key_id}
    assert store.records[already.key_id].revocation_reason == "old"
    assert store.records[other.key_id].revoked_at is None


@pytest.mark.asyncio
async def test_each_operation_runs_under_the_scope_its_contract_names(store, management) -> None:
    """Lookups and revokes by key ID run platform-scoped, the rest in the named tenant."""
    record = _issued(store)
    await management.list_keys(operator="op", tenant_id="engineering")
    await management.revoke_key(operator="op", key_id=record.key_id, reason="r")
    await management.revoke_key(operator="op", key_id=record.key_id, reason="again")
    await management.revoke_owner(
        operator="op", tenant_id="engineering", owner="user-demo", reason="r"
    )

    scopes = {name: (ctx.access.boundary, str(ctx.tenant_id)) for name, ctx in store.contexts}

    assert scopes["get_by_key_id"][0] == "platform"
    assert scopes["revoke"][0] == "platform"
    assert scopes["list_for_tenant"] == ("tenant", "engineering")
    assert scopes["revoke_by_owner"] == ("tenant", "engineering")
    assert all(ctx.access.principal_id == "op" for _, ctx in store.contexts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tenant", "message"),
    [
        pytest.param("", "tenant_id must not be empty", id="empty"),
        pytest.param("  ", TENANT_ID_CHARACTER_MESSAGE, id="blank"),
        pytest.param(" engineering", TENANT_ID_CHARACTER_MESSAGE, id="padded"),
        pytest.param("engineering\u200b", TENANT_ID_CHARACTER_MESSAGE, id="zero-width-space"),
        pytest.param("*", "tenant_id must name one tenant, not *", id="wildcard"),
        pytest.param("t" * 129, "tenant_id must be at most 128 characters", id="too-long"),
    ],
)
async def test_a_tenant_scoped_operation_refuses_an_id_no_tenant_can_have(
    store, management, tenant, message
) -> None:
    """A malformed tenant ID is a policy error with core's text, never stripped.

    Kills: the core rule left out, so the storage context fails with a Pydantic error that
    holds the tenant ID.
    """
    with pytest.raises(ApiKeyPolicyError) as raised:
        await management.list_keys(operator="op", tenant_id=tenant)

    assert str(raised.value) == message
    assert store.contexts == []


@pytest.mark.asyncio
async def test_the_reserved_platform_tenant_is_a_policy_error_not_a_crash(
    store, management
) -> None:
    """The reserved platform tenant is refused before the store is reached."""
    operations = (
        management.list_keys(operator="op", tenant_id=PLATFORM_TENANT_ID),
        management.revoke_owner(
            operator="op", tenant_id=PLATFORM_TENANT_ID, owner="user-x", reason="r"
        ),
    )

    for operation in operations:
        with pytest.raises(ApiKeyPolicyError, match="reserved platform scope"):
            await operation
    assert store.contexts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", ["", "   ", "o" * 256])
async def test_an_unusable_operator_identity_is_a_policy_error(store, management, operator) -> None:
    """A blank or overlong operator is refused before any key changes."""
    record = _issued(store)
    operations = (
        management.list_keys(operator=operator, tenant_id="engineering"),
        management.revoke_owner(
            operator=operator, tenant_id="engineering", owner="user-x", reason="r"
        ),
        management.revoke_key(operator=operator, key_id=record.key_id, reason="r"),
    )

    for operation in operations:
        with pytest.raises(ApiKeyPolicyError, match="operator identity"):
            await operation
    assert store.records[record.key_id].revoked_at is None
