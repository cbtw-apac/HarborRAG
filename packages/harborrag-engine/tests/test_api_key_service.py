"""Key verification and revocation rules, exercised with in-memory ports."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.ports.api_keys import ApiKeyRecord, AuthStoreUnavailable
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.api_keys import generate_key, hash_key
from harborrag_core.security.context import PLATFORM_TENANT_ID
from harborrag_engine.security import (
    ApiKeyManagementService,
    ApiKeyPolicyError,
    ApiKeyVerificationService,
    KeyNotFound,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


class FakeStore:
    """Implements both ports over a dict; records every lookup and storage context."""

    def __init__(self) -> None:
        self.records: dict[str, ApiKeyRecord] = {}
        self.lookups: list[str] = []
        self.contexts: list[tuple[str, StorageOperationContext]] = []
        self.unavailable = False

    async def get_by_key_id(
        self, key_id: str, *, context: StorageOperationContext
    ) -> ApiKeyRecord | None:
        """Return the stored key, recording the lookup."""
        self.lookups.append(key_id)
        self.contexts.append(("get_by_key_id", context))
        if self.unavailable:
            raise AuthStoreUnavailable("down")
        return self.records.get(key_id)

    async def revoke(
        self, key_id: str, *, at: datetime, by: str, reason: str, context: StorageOperationContext
    ) -> bool:
        """Revoke an active key; ``False`` when it is unknown or already revoked."""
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


def _issued(
    store: FakeStore, environment: str = "prod", **overrides: object
) -> tuple[str, ApiKeyRecord]:
    """Store a new key, changed by ``overrides``; return its raw key and its record."""
    new = generate_key(environment)
    record = ApiKeyRecord(
        key_id=new.key_id,
        tenant_id="engineering",
        owner="user-demo",
        name="laptop",
        secret_hash=new.secret_hash,
        environment=environment,
        created_at=NOW - timedelta(days=1),
        created_by="operator@host",
        expires_at=NOW + timedelta(days=30),
    )
    record = replace(record, **overrides)  # type: ignore[arg-type]
    store.records[record.key_id] = record
    return new.raw_key, record


@pytest.fixture
def store() -> FakeStore:
    """An empty in-memory key store."""
    return FakeStore()


@pytest.fixture
def verifier(store: FakeStore) -> ApiKeyVerificationService:
    """A prod verifier over ``store``, its clock stopped at ``NOW``."""
    return ApiKeyVerificationService(store, environment="prod", clock=lambda: NOW)


@pytest.mark.asyncio
async def test_a_valid_key_yields_the_stored_tenant(store, verifier) -> None:
    """A valid key yields the stored tenant, owner and expiry."""
    raw, record = _issued(store)

    verified = await verifier.verify_key(raw)

    assert verified is not None
    assert verified.tenant_id == "engineering"
    assert verified.owner == "user-demo"
    assert verified.key_id == record.key_id
    assert verified.expires_at == record.expires_at


@pytest.mark.asyncio
async def test_wrong_secret_revoked_and_expired_keys_are_denied(store, verifier) -> None:
    """A wrong secret, a revoked key and an expired one are denied; expiry is exclusive."""
    raw, _ = _issued(store)
    head, secret = raw.rsplit(".", 1)
    wrong = f"{head}.{('A' if secret[0] != 'A' else 'B') + secret[1:]}"
    assert await verifier.verify_key(wrong) is None

    revoked_raw, _ = _issued(store, revoked_at=NOW - timedelta(minutes=1))
    assert await verifier.verify_key(revoked_raw) is None

    expired_raw, _ = _issued(store, expires_at=NOW - timedelta(seconds=1))
    assert await verifier.verify_key(expired_raw) is None

    edge_raw, _ = _issued(store, expires_at=NOW)
    assert await verifier.verify_key(edge_raw) is None


@pytest.mark.asyncio
async def test_other_environment_or_malformed_keys_never_reach_the_store(store, verifier) -> None:
    """A key of another environment, or no key at all, is denied without a lookup."""
    dev_raw, _ = _issued(store, environment="dev")

    assert await verifier.verify_key(dev_raw) is None
    assert await verifier.verify_key("not-a-key") is None
    assert await verifier.verify_key(hash_key(dev_raw)) is None
    assert store.lookups == []


@pytest.mark.asyncio
async def test_a_row_from_another_environment_is_denied_even_if_it_parses(store, verifier) -> None:
    """A prod key whose stored row says dev, as in a copied database, is denied."""
    raw, _ = _issued(store, environment="dev")
    raw_prod = raw.replace("hrk_dev_", "hrk_prod_", 1)
    record = store.records[next(iter(store.records))]
    store.records[record.key_id] = replace(record, secret_hash=hash_key(raw_prod))

    assert await verifier.verify_key(raw_prod) is None


@pytest.mark.asyncio
async def test_store_outage_propagates_rather_than_looking_like_a_bad_key(store, verifier) -> None:
    """A store outage raises, so callers can tell it from a bad key."""
    raw, _ = _issued(store)
    store.unavailable = True

    with pytest.raises(AuthStoreUnavailable):
        await verifier.verify_key(raw)


@pytest.fixture
def management(store: FakeStore) -> ApiKeyManagementService:
    """A prod management service over ``store``, its clock stopped at ``NOW``."""
    return ApiKeyManagementService(store, environment="prod", clock=lambda: NOW)


@pytest.mark.asyncio
async def test_revoke_requires_a_reason_and_is_idempotent(store, management) -> None:
    """A blank reason is refused; a second revocation keeps the first reason."""
    _, record = _issued(store)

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
    _, a = _issued(store)
    _, b = _issued(store)
    _, already = _issued(store, revoked_at=NOW - timedelta(days=1), revocation_reason="old")
    _, other = _issued(store, owner="user-other")

    revoked = await management.revoke_owner(
        operator="op", tenant_id="engineering", owner="user-demo", reason="left"
    )

    assert set(revoked) == {a.key_id, b.key_id}
    assert store.records[already.key_id].revocation_reason == "old"
    assert store.records[other.key_id].revoked_at is None


@pytest.mark.asyncio
async def test_a_stored_wildcard_tenant_is_refused_at_verification(store, verifier) -> None:
    """A row naming the ``*`` tenant, written by other means, never verifies."""
    raw, _ = _issued(store, tenant_id="*")

    assert await verifier.verify_key(raw) is None


@pytest.mark.asyncio
async def test_each_operation_runs_under_the_scope_its_contract_names(store, management) -> None:
    """Lookups and revokes by key ID run platform-scoped, the rest in the named tenant."""
    raw, record = _issued(store)
    await ApiKeyVerificationService(store, environment="prod", clock=lambda: NOW).verify_key(raw)
    await management.list_keys(operator="op", tenant_id="engineering")
    await management.revoke_key(operator="op", key_id=record.key_id, reason="r")
    await management.revoke_owner(
        operator="op", tenant_id="engineering", owner="user-demo", reason="r"
    )

    scopes = {name: (ctx.access.boundary, str(ctx.tenant_id)) for name, ctx in store.contexts}

    assert scopes["get_by_key_id"][0] == "platform"
    assert scopes["revoke"][0] == "platform"
    assert scopes["list_for_tenant"] == ("tenant", "engineering")
    assert scopes["revoke_by_owner"] == ("tenant", "engineering")
    assert all(
        ctx.access.principal_id == "op" for name, ctx in store.contexts if name != "get_by_key_id"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant", ["", "  ", " engineering"])
async def test_a_tenant_scoped_operation_refuses_a_blank_or_padded_tenant(
    management, tenant
) -> None:
    """A blank or padded tenant ID is refused, never stripped."""
    with pytest.raises(ApiKeyPolicyError):
        await management.list_keys(operator="op", tenant_id=tenant)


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
    _, record = _issued(store)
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
