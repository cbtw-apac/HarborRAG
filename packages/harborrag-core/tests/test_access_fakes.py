"""The in-memory permission store's own test controls.

The port behaviour it shares with the SQL reader is pinned by the contract suite in
``packages/harborrag-adapters/tests/acl/test_permission_reader_contract.py``. Three of
those cases are repeated here, so the core suite alone catches a broken fake.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthorizationUnavailableError,
    UnknownReferenceError,
)
from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    TenantId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_admin import (
    AuditActor,
    KeyIssue,
    NewGrant,
    NewGroup,
    NewUser,
    TenantBootstrap,
)
from harborrag_core.security.access_rules import DocumentFacts, Narrowing
from harborrag_core.security.api_keys import parse_key
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    CANARY_ISSUED_AT,
)
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("CANARY-TENANT-A")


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


ACTOR = AuditActor.system("test")


@pytest.mark.asyncio
async def test_all_tenants_and_tenant_grant_of_one_group_collide() -> None:
    """Kills the mutant that compares ``all_tenants`` too, so both grants could exist.

    The SQL index ``uq_acl_grants_target`` ignores ``all_tenants``. The ALL grant is built by
    hand because ``NewGrant`` refuses it, and seeded because ``apply`` cannot create it.
    """
    store, _ = build()
    hr = store.group_id("HR")
    everywhere = Grant(new_grant_id(), hr, ResourceRef(TENANT, all_tenants=True), GrantRole.READER)
    store.seed_grant(everywhere)
    counts = store.row_counts()

    tenant_level = NewGrant(Grant(new_grant_id(), hr, ResourceRef(TENANT), GrantRole.READER))
    with pytest.raises(HarborAlreadyExistsError) as info:
        await store.apply(tenant_level, actor=ACTOR, at=CANARY_ISSUED_AT)

    assert info.value.details["existing_id"] == everywhere.grant_id
    assert store.row_counts() == counts
    assert store.audit == []


@pytest.mark.asyncio
async def test_new_user_in_unknown_tenant_is_unknown_reference() -> None:
    """Kills the mutant that stores a user in a tenant that has no ``tenants`` row."""
    store, _ = build()
    change = NewUser(TenantId("CANARY-NOWHERE"), new_user_id(), "lost@example.com", "Lost")

    with pytest.raises(UnknownReferenceError) as info:
        await store.apply(change, actor=ACTOR, at=CANARY_ISSUED_AT)

    assert info.value.details == {"field": "tenant_id"}


@pytest.mark.asyncio
async def test_resources_only_holds_no_people_groups_grants_or_keys() -> None:
    """Kills the mutant that loads people into the pre-bootstrap state."""
    store = InMemoryAccessStore.resources_only(CANARY_CORPUS)

    counts = store.row_counts()
    located = await store.locate(TENANT, Narrowing())

    assert {table: count for table, count in counts.items() if table != "tenants"} == {
        "acl_users": 0,
        "acl_groups": 0,
        "acl_group_memberships": 0,
        "acl_grants": 0,
        "acl_api_keys": 0,
        "acl_audit_log": 0,
    }
    assert counts["tenants"] == 2
    assert located.tenant_exists


@pytest.mark.asyncio
async def test_refused_bootstrap_does_not_create_the_tenant_row() -> None:
    """Kills the mutant that adds the tenant row before the other bootstrap checks pass.

    Only a seeded admin grant on a tenant without a row can reach the refusal here.
    """
    store = InMemoryAccessStore.resources_only(CANARY_CORPUS)
    tenant = TenantId("CANARY-FRESH")
    group_id = new_group_id()
    store.seed_grant(Grant(new_grant_id(), group_id, ResourceRef(tenant), GrantRole.ADMIN))
    user_id = new_user_id()
    bootstrap = TenantBootstrap(
        NewUser(tenant, user_id, "fresh.admin@example.com", "Fresh Admin"),
        NewGroup(tenant, group_id, "Tenant-Admins"),
        NewGrant(Grant(new_grant_id(), group_id, ResourceRef(tenant), GrantRole.ADMIN)),
        KeyIssue(
            ApiKeyId("0" * 24),
            Caller(CallerKind.USER, user_id, tenant),
            "first",
            "dev",
            CANARY_ISSUED_AT + timedelta(days=30),
            secret_hash="0" * 64,
        ),
    )
    counts = store.row_counts()

    with pytest.raises(HarborAlreadyExistsError):
        await store.apply(bootstrap, actor=ACTOR, at=CANARY_ISSUED_AT)

    assert store.row_counts() == counts
    assert not (await store.locate(tenant, Narrowing())).tenant_exists


@pytest.mark.asyncio
async def test_remove_member_drops_the_group_from_the_loaded_key() -> None:
    """Kills a ``remove_member`` that leaves the group, or its grants, on the loaded key."""
    store, raw_keys = build()

    store.remove_member("hr.user", "Recruitment")

    loaded = await store.load_key(key_id_of(raw_keys["hr.user"]))
    assert loaded is not None
    assert loaded.group_ids == {store.group_id("HR")}
    assert {grant.group_id for grant in loaded.grants} == {store.group_id("HR")}
    assert len(loaded.grants) == 2


def test_remove_member_of_a_non_member_is_a_key_error() -> None:
    """Kills a ``remove_member`` that silently accepts a user outside the group."""
    store, _ = build()

    with pytest.raises(KeyError):
        store.remove_member("eng.user", "Recruitment")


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


@pytest.mark.asyncio
async def test_put_document_is_visible_to_document_facts() -> None:
    """Kills a ``put_document`` that stores nothing, so a final check cannot see the document."""
    store, _ = build()
    existing = store.document("employees", CANARY_DOCUMENT_NAME)
    added = DocumentFacts(DocumentId("doc-added"), existing.labels, existing.active_version_id)

    store.put_document(added)

    assert (await store.document_facts([added.document_id]))[added.document_id] == added


@pytest.mark.asyncio
async def test_removed_document_is_unknown_to_document_facts() -> None:
    """Kills a ``remove_document`` that removes nothing, so a purged document stays readable."""
    store, _ = build()
    document_id = store.document("employees", CANARY_DOCUMENT_NAME).document_id

    store.remove_document(document_id)

    assert dict(await store.document_facts([document_id])) == {}
