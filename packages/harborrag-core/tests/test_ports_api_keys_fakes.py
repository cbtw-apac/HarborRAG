"""Contract tests for the API key port, run against the in-memory fake.

The port names the scope each operation needs: lookups by key ID are platform-scoped,
everything on one tenant's keys is scoped to that tenant.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.invariants import HarborInvariantError
from harborrag_core.ports.api_keys import ApiKeyManager, ApiKeyRecord
from harborrag_core.schemas.ids import TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.context import AccessContext
from harborrag_core.testing.api_key_fakes import FakeApiKeyStore

pytestmark = pytest.mark.contract

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
PLATFORM = StorageOperationContext.platform("op")
ENGINEERING = StorageOperationContext.for_access(
    AccessContext(principal_id="op", tenant_id=TenantId("engineering"))
)
OTHER = StorageOperationContext.for_access(
    AccessContext(principal_id="op", tenant_id=TenantId("other"))
)


def _record(key_id: str, **overrides: object) -> ApiKeyRecord:
    fields: dict[str, object] = {
        "key_id": key_id,
        "tenant_id": "engineering",
        "owner": "user-demo",
        "name": "laptop",
        "secret_hash": "a" * 64,
        "environment": "dev",
        "created_at": NOW,
        "created_by": "op@host",
        "expires_at": NOW + timedelta(days=1),
    } | overrides
    return ApiKeyRecord(**fields)  # type: ignore[arg-type]


def _seed(store: FakeApiKeyStore, *records: ApiKeyRecord) -> None:
    store.records.update({record.key_id: record for record in records})


@pytest.fixture
def store() -> FakeApiKeyStore:
    return FakeApiKeyStore()


def test_the_fake_implements_its_port(store: FakeApiKeyStore) -> None:
    manager: ApiKeyManager = store

    assert manager is store


@pytest.mark.asyncio
async def test_scoped_operations_accept_the_scope_their_contract_names(
    store: FakeApiKeyStore,
) -> None:
    _seed(store, _record("a" * 24))

    assert await store.get_by_key_id("a" * 24, context=PLATFORM) == _record("a" * 24)
    assert [r.key_id for r in await store.list_for_tenant("engineering", context=ENGINEERING)] == [
        "a" * 24
    ]
    assert await store.revoke("a" * 24, at=NOW, by="op", reason="lost", context=PLATFORM)


Operation = Callable[[FakeApiKeyStore], Awaitable[object]]

REJECTED: list[tuple[str, Operation]] = [
    ("get_by_key_id under a tenant", lambda s: s.get_by_key_id("a" * 24, context=ENGINEERING)),
    (
        "revoke under a tenant",
        lambda s: s.revoke("a" * 24, at=NOW, by="op", reason="r", context=ENGINEERING),
    ),
    ("list under the platform", lambda s: s.list_for_tenant("engineering", context=PLATFORM)),
    ("list under another tenant", lambda s: s.list_for_tenant("engineering", context=OTHER)),
    (
        "revoke_by_owner under the platform",
        lambda s: s.revoke_by_owner(
            "engineering", "user-demo", at=NOW, by="op", reason="r", context=PLATFORM
        ),
    ),
    (
        "revoke_by_owner under another tenant",
        lambda s: s.revoke_by_owner(
            "engineering", "user-demo", at=NOW, by="op", reason="r", context=OTHER
        ),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "operation"), REJECTED, ids=[case for case, _ in REJECTED])
async def test_scoped_operations_refuse_any_other_scope_and_change_nothing(
    store: FakeApiKeyStore, case: str, operation: Operation
) -> None:
    _seed(store, _record("a" * 24))
    before = dict(store.records)

    with pytest.raises(HarborInvariantError):
        await operation(store)

    assert store.records == before, case


@pytest.mark.asyncio
async def test_revoke_reports_false_for_an_unknown_or_already_revoked_key(
    store: FakeApiKeyStore,
) -> None:
    _seed(store, _record("a" * 24))

    assert await store.revoke("a" * 24, at=NOW, by="op", reason="lost", context=PLATFORM)
    assert not await store.revoke("a" * 24, at=NOW, by="op", reason="again", context=PLATFORM)
    assert not await store.revoke("f" * 24, at=NOW, by="op", reason="typo", context=PLATFORM)
    assert store.records["a" * 24].revocation_reason == "lost"


@pytest.mark.asyncio
async def test_revoke_by_owner_changes_only_that_owners_active_keys(
    store: FakeApiKeyStore,
) -> None:
    _seed(
        store,
        _record("a" * 24, created_at=NOW - timedelta(minutes=2)),
        _record("b" * 24, created_at=NOW - timedelta(minutes=1)),
        _record("c" * 24, revoked_at=NOW - timedelta(days=1)),
        _record("d" * 24, owner="user-other"),
        _record("e" * 24, created_at=NOW - timedelta(days=3), expires_at=NOW - timedelta(days=1)),
    )

    revoked = await store.revoke_by_owner(
        "engineering", "user-demo", at=NOW, by="op", reason="left", context=ENGINEERING
    )

    assert revoked == ["a" * 24, "b" * 24]
    listed = await store.list_for_tenant("engineering", context=ENGINEERING)
    # Newest first; c and d share created_at, so key_id breaks the tie.
    assert [r.key_id for r in listed] == ["c" * 24, "d" * 24, "b" * 24, "a" * 24, "e" * 24]
    assert {r.key_id for r in listed if r.revoked_at is None} == {"d" * 24, "e" * 24}


@pytest.mark.asyncio
async def test_a_tenant_lists_only_its_own_keys(store: FakeApiKeyStore) -> None:
    _seed(store, _record("a" * 24), _record("b" * 24, tenant_id="other"))

    assert [r.key_id for r in await store.list_for_tenant("other", context=OTHER)] == ["b" * 24]
