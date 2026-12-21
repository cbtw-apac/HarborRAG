"""Key revocation rules, exercised with an in-memory port."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.ports.api_keys import ApiKeyRecord
from harborrag_core.security.api_keys import generate_key
from harborrag_engine.security import ApiKeyManagementService, ApiKeyPolicyError

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


class FakeStore:
    """Implements the manager port over a dict."""

    def __init__(self) -> None:
        self.records: dict[str, ApiKeyRecord] = {}

    async def revoke(self, key_id: str, *, at: datetime, by: str, reason: str) -> bool:
        """Revoke an active key, returning ``False`` when it is unknown or already revoked."""
        record = self.records.get(key_id)
        if record is None or record.revoked_at is not None:
            return False
        self.records[key_id] = replace(
            record, revoked_at=at, revoked_by=by, revocation_reason=reason
        )
        return True

    async def revoke_by_owner(
        self, tenant_id: str, owner: str, *, at: datetime, by: str, reason: str
    ) -> list[str]:
        """Revoke the owner's active keys in the tenant, as the SQL adapter does."""
        revoked = []
        for key_id, record in self.records.items():
            if (
                (record.tenant_id, record.owner) == (tenant_id, owner)
                and record.revoked_at is None
                and record.expires_at > at
            ):
                await self.revoke(key_id, at=at, by=by, reason=reason)
                revoked.append(key_id)
        return revoked

    async def list_for_tenant(self, tenant_id: str) -> list[ApiKeyRecord]:
        """Return the tenant's keys."""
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

    with pytest.raises(ApiKeyPolicyError, match="reason"):
        await management.revoke_key(operator="op", key_id=record.key_id, reason="  ")

    assert await management.revoke_key(operator="op", key_id=record.key_id, reason="lost")
    assert not await management.revoke_key(operator="op", key_id=record.key_id, reason="again")
    assert store.records[record.key_id].revocation_reason == "lost"


@pytest.mark.asyncio
async def test_revoke_owner_only_touches_that_owners_active_keys(
    store: FakeStore, management: ApiKeyManagementService
) -> None:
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
