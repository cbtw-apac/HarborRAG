"""The in-memory permission store's own test controls.

The port behaviour it shares with the SQL reader is pinned by the contract suite in
``packages/harborrag-adapters/tests/acl/test_permission_reader_contract.py``. Three of
those cases are repeated here, so the core suite alone catches a broken fake.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, TenantId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.api_keys import parse_key
from harborrag_core.security.grants import Caller
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.acl_canary import CANARY_CORPUS, CANARY_ISSUED_AT

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("CANARY-CBTW")


def build() -> tuple[InMemoryAccessStore, dict[str, str]]:
    """Return the canary store, keys issued at ``CANARY_ISSUED_AT``, and its raw keys."""
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    return store, dict(raw_keys)


def key_id_of(raw_key: str) -> ApiKeyId:
    """Return the key ID inside a raw key."""
    parsed = parse_key(raw_key)
    assert parsed is not None
    return ApiKeyId(parsed.key_id)


@pytest.mark.asyncio
async def test_calls_count_each_method() -> None:
    """Kills the mutant that counts every call under one method name."""
    store, _ = build()

    await store.locate(TENANT, Narrowing())
    await store.locate(TENANT, Narrowing())
    await store.document_facts([DocumentId("doc_x")])

    assert store.calls["locate"] == 2
    assert store.calls["document_facts"] == 1
    assert store.calls["load_key"] == 0


@pytest.mark.asyncio
async def test_failing_store_still_counts_the_call() -> None:
    """Kills the mutant that raises before counting the call."""
    store, _ = build()
    store.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await store.locate(TENANT, Narrowing())

    assert store.calls["locate"] == 1


@pytest.mark.asyncio
async def test_from_corpus_uses_environment_and_issue_time() -> None:
    """Kills the mutant that ignores ``environment`` or ``issued_at``."""
    issued = datetime(2027, 3, 1, tzinfo=UTC)
    store, raw_keys = InMemoryAccessStore.from_corpus(
        CANARY_CORPUS, environment="staging", issued_at=issued
    )

    loaded = await store.load_key(key_id_of(raw_keys["acl.admin"]))

    assert raw_keys["acl.admin"].startswith("hrk_staging_")
    assert loaded is not None
    assert loaded.environment == "staging"
    assert loaded.expires_at == issued + timedelta(days=90)


@pytest.mark.asyncio
async def test_from_corpus_defaults_issue_time_to_now() -> None:
    """Kills the mutant that defaults the issue time to ``CANARY_ISSUED_AT``."""
    before = utc_now()
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS)

    loaded = await store.load_key(key_id_of(raw_keys["hr.user"]))

    assert loaded is not None
    assert before + timedelta(days=90) <= loaded.expires_at <= utc_now() + timedelta(days=90)


@pytest.mark.asyncio
@pytest.mark.parametrize("key_name", ["hr.user", "workflow.service"])
async def test_load_key_is_none_when_owner_was_deleted(key_name: str) -> None:
    """A key whose user or service group is gone loads as ``None``.

    Only the fake can reach this case: in SQL the key's foreign keys to ``acl_users`` and
    ``acl_groups`` are RESTRICT, so an owner with a key cannot be deleted. The adapters
    schema test ``test_owner_with_key_cannot_be_deleted`` pins that refusal.
    """
    store, raw_keys = build()
    store.delete_owner(key_name)

    assert await store.load_key(key_id_of(raw_keys[key_name])) is None
    other = await store.load_key(key_id_of(raw_keys["eng.user"]))
    assert other is not None


@pytest.mark.asyncio
async def test_fake_caller_grants_of_deleted_service_group_is_empty() -> None:
    """Kills the mutant that keeps a deleted service group's grants."""
    store, raw_keys = build()
    loaded = await store.load_key(key_id_of(raw_keys["workflow.service"]))
    assert loaded is not None
    assert loaded.grants
    store.delete_owner("workflow.service")

    assert await store.caller_grants(loaded.caller) == (frozenset(), ())


@pytest.mark.asyncio
async def test_fake_locate_reports_tenant_existence() -> None:
    """Kills the mutant that always reports the tenant as existing or as missing."""
    store, _ = build()

    known = await store.locate(TENANT, Narrowing())
    other = await store.locate(TenantId("CANARY-TENANT-B"), Narrowing())
    missing = await store.locate(TenantId("CANARY-NOPE"), Narrowing())

    assert (known.tenant_exists, other.tenant_exists, missing.tenant_exists) == (True, True, False)


@pytest.mark.asyncio
async def test_fake_caller_grants_are_ordered_by_grant_id() -> None:
    """Kills the mutant that returns grants in corpus order, which is descending by ID."""
    store, raw_keys = build()
    loaded = await store.load_key(key_id_of(raw_keys["hr.user"]))
    assert loaded is not None

    _, grants = await store.caller_grants(loaded.caller)

    assert len(grants) > 1
    assert [grant.grant_id for grant in grants] == sorted(grant.grant_id for grant in grants)


@pytest.mark.asyncio
@pytest.mark.parametrize("key_name", ["hr.user", "workflow.service"])
async def test_fake_caller_named_with_another_tenant_has_no_groups_or_grants(
    key_name: str,
) -> None:
    """Kills the mutant that ignores ``caller.tenant_id`` and returns the groups anyway."""
    store, raw_keys = build()
    loaded = await store.load_key(key_id_of(raw_keys[key_name]))
    assert loaded is not None
    assert loaded.group_ids
    elsewhere = Caller(loaded.caller.kind, loaded.caller.id, TenantId("CANARY-TENANT-B"))

    assert await store.caller_grants(elsewhere) == (frozenset(), ())


@pytest.mark.asyncio
async def test_fake_document_facts_of_no_ids_skips_the_store() -> None:
    """Kills the mutants that count the call or check ``fail`` before checking for no IDs."""
    store, _ = build()
    store.fail = True

    facts = await store.document_facts([])

    assert dict(facts) == {}
    assert store.calls["document_facts"] == 0
