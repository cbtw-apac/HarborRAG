"""The in-memory permission store behaves like the port says."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.ports.access import PermissionReader
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, ProjectId, SourceId, TenantId
from harborrag_core.security import CallerKind, GrantRole
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.api_keys import hash_matches, parse_key
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.acl_canary import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_version_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("CANARY-CBTW")


def build() -> tuple[InMemoryAccessStore, dict[str, str]]:
    return InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)


def key_id_of(raw_key: str) -> ApiKeyId:
    parsed = parse_key(raw_key)
    assert parsed is not None
    return ApiKeyId(parsed.key_id)


def test_in_memory_store_is_a_permission_reader() -> None:
    store, _ = build()

    assert isinstance(store, PermissionReader)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["load_key", "caller_grants", "locate", "document_facts"])
async def test_failing_store_raises_unavailable_on_every_method(method: str) -> None:
    store, raw_keys = build()
    loaded = await store.load_key(key_id_of(raw_keys["hr.user"]))
    assert loaded is not None
    calls = {
        "load_key": lambda: store.load_key(loaded.key_id),
        "caller_grants": lambda: store.caller_grants(loaded.caller),
        "locate": lambda: store.locate(TENANT, Narrowing()),
        "document_facts": lambda: store.document_facts([DocumentId("doc_x")]),
    }
    store.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await calls[method]()

    assert store.calls[method] == 1 + (method == "load_key")


@pytest.mark.asyncio
async def test_load_key_returns_owner_groups_and_grants_for_hr_user() -> None:
    store, raw_keys = build()
    raw = raw_keys["hr.user"]

    loaded = await store.load_key(key_id_of(raw))

    assert loaded is not None
    assert loaded.caller.kind is CallerKind.USER
    assert loaded.caller.id == store.user_id("hr.user")
    assert loaded.caller.tenant_id == TENANT
    assert loaded.group_ids == {store.group_id("HR"), store.group_id("Recruitment")}
    targets = {(g.group_id, g.target.source_id, g.role) for g in loaded.grants}
    assert targets == {
        (store.group_id("HR"), canary_source_id("cpm"), GrantRole.READER),
        (store.group_id("HR"), canary_source_id("rhr"), GrantRole.READER),
        (store.group_id("Recruitment"), canary_source_id("rhr"), GrantRole.READER),
    }
    assert hash_matches(raw, loaded.secret_hash)
    assert loaded.environment == "dev"
    assert loaded.expires_at == CANARY_ISSUED_AT + timedelta(days=90)
    assert loaded.revoked_at is None
    assert isinstance(loaded.grants, tuple)
    assert isinstance(loaded.group_ids, frozenset)


@pytest.mark.asyncio
async def test_load_key_for_service_key_acts_as_its_group() -> None:
    store, raw_keys = build()

    loaded = await store.load_key(key_id_of(raw_keys["workflow.service"]))

    assert loaded is not None
    group = store.group_id("Workflow-Service")
    assert loaded.caller.kind is CallerKind.SERVICE
    assert loaded.caller.id == group
    assert loaded.group_ids == {group}
    assert [g.target.source_id for g in loaded.grants] == [canary_source_id("tech")]


@pytest.mark.asyncio
async def test_load_key_for_user_without_group_has_nothing() -> None:
    store, raw_keys = build()

    loaded = await store.load_key(key_id_of(raw_keys["nogroup.user"]))

    assert loaded is not None
    assert loaded.group_ids == frozenset()
    assert loaded.grants == ()


@pytest.mark.asyncio
async def test_load_key_unknown_key_is_none() -> None:
    store, _ = build()

    assert await store.load_key(ApiKeyId("0" * 24)) is None


@pytest.mark.asyncio
async def test_caller_grants_match_load_key() -> None:
    store, raw_keys = build()
    loaded = await store.load_key(key_id_of(raw_keys["eng.user"]))
    assert loaded is not None

    groups, grants = await store.caller_grants(loaded.caller)

    assert (groups, grants) == (loaded.group_ids, loaded.grants)


@pytest.mark.asyncio
async def test_revoke_grant_removes_that_grant_only() -> None:
    store, raw_keys = build()
    store.revoke_grant("HR", "cpm")

    loaded = await store.load_key(key_id_of(raw_keys["hr.user"]))

    assert loaded is not None
    assert {g.target.source_id for g in loaded.grants} == {canary_source_id("rhr")}
    with pytest.raises(KeyError):
        store.revoke_grant("HR", "cpm")


@pytest.mark.asyncio
async def test_revoke_key_and_set_key_expiry() -> None:
    store, raw_keys = build()
    key_id = key_id_of(raw_keys["hr.user"])
    at = datetime(2026, 2, 1, tzinfo=UTC)

    store.revoke_key("hr.user", at)
    store.set_key_expiry("hr.user", at)
    loaded = await store.load_key(key_id)

    assert loaded is not None
    assert loaded.revoked_at == at
    assert loaded.expires_at == at


@pytest.mark.asyncio
async def test_from_corpus_uses_environment_and_issue_time() -> None:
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
    before = utc_now()
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS)

    loaded = await store.load_key(key_id_of(raw_keys["hr.user"]))

    assert loaded is not None
    assert before + timedelta(days=90) <= loaded.expires_at <= utc_now() + timedelta(days=90)


@pytest.mark.asyncio
@pytest.mark.parametrize("key_name", ["hr.user", "workflow.service"])
async def test_load_key_is_none_when_owner_was_deleted(key_name: str) -> None:
    store, raw_keys = build()
    store.delete_owner(key_name)

    assert await store.load_key(key_id_of(raw_keys[key_name])) is None
    other = await store.load_key(key_id_of(raw_keys["eng.user"]))
    assert other is not None


@pytest.mark.asyncio
async def test_locate_and_document_facts_results_are_read_only() -> None:
    store, _ = build()
    canary = store.document("cpm", "canary.md")

    located = await store.locate(TENANT, Narrowing(project_ids=frozenset({ProjectId("x")})))
    facts = await store.document_facts([canary.document_id])

    for mapping in (located.projects, located.sources, facts):
        assert not hasattr(mapping, "__setitem__")
    assert not isinstance(located.projects, dict)
    assert not isinstance(facts, dict)


@pytest.mark.asyncio
async def test_locate_returns_existing_items_of_any_tenant_and_skips_unknown() -> None:
    store, _ = build()
    narrowing = Narrowing(
        project_ids=frozenset({canary_project_id("canary-project-b"), ProjectId("missing")}),
        source_ids=frozenset({canary_source_id("tenantb"), SourceId("src_missing")}),
    )

    located = await store.locate(TENANT, narrowing)

    assert dict(located.projects) == {canary_project_id("canary-project-b"): "CANARY-TENANT-B"}
    assert set(located.sources) == {canary_source_id("tenantb")}
    assert located.sources[canary_source_id("tenantb")].tenant_id == "CANARY-TENANT-B"


@pytest.mark.asyncio
async def test_document_facts_gives_active_version_and_skips_unknown() -> None:
    store, _ = build()
    canary = store.document("cpm", "canary.md")
    ids = [canary.document_id, DocumentId("doc_missing")]

    facts = await store.document_facts(ids)

    assert set(facts) == {canary.document_id}
    assert canary.document_id == canary_document_id(CANARY_CORPUS.documents[0])
    assert facts[canary.document_id].active_version_id == canary_version_id(
        CANARY_CORPUS.documents[0], 2
    )
    assert canary.labels.source_id == canary_source_id("cpm")


@pytest.mark.asyncio
async def test_calls_count_each_method() -> None:
    store, _ = build()

    await store.locate(TENANT, Narrowing())
    await store.locate(TENANT, Narrowing())
    await store.document_facts([])

    assert store.calls["locate"] == 2
    assert store.calls["document_facts"] == 1
    assert store.calls["load_key"] == 0
