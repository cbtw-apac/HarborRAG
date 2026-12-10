from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    TenantRequiredError,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import ProjectId, TenantId, new_grant_id
from harborrag_core.security.access_rules import Action, Narrowing, in_scope
from harborrag_core.security.context import ScopeCoverage
from harborrag_core.security.grants import CallerAccess, Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.acl_canary import (
    CANARY_CORPUS,
    CBTW,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)
from harborrag_engine.security import AccessRequest, AccessService, AccessServiceOptions

pytestmark = [pytest.mark.unit, pytest.mark.acl]


async def _access(store: InMemoryAccessStore, name: str) -> CallerAccess:
    loaded = await store.load_key(store.key_id(name))
    assert loaded is not None
    return CallerAccess(
        caller=loaded.caller,
        key_id=loaded.key_id,
        group_ids=loaded.group_ids,
        grants=loaded.grants,
        key_expires_at=loaded.expires_at,
    )


def _service(store: InMemoryAccessStore) -> AccessService:
    return AccessService(store, AccessServiceOptions(environment="dev"))


@pytest.fixture
def store() -> InMemoryAccessStore:
    built, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    return built


@pytest.mark.asyncio
async def test_check_request_out_of_scope_targets_raise_identical_not_found(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "hr.user")
    service = _service(store)
    requests = [
        AccessRequest(Action.SEARCH, tenant_id=TenantId(TENANT_B)),
        AccessRequest(
            Action.SEARCH, narrowing=Narrowing(project_ids=frozenset({ProjectId("prj_random")}))
        ),
        AccessRequest(
            Action.SEARCH,
            narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_INTERNAL)})),
        ),
    ]

    errors: list[HarborNotFoundError] = []
    for request in requests:
        with pytest.raises(HarborNotFoundError) as raised:
            await service.check_request(access, request)
        errors.append(raised.value)

    assert {type(error) for error in errors} == {HarborNotFoundError}
    assert {str(error) for error in errors} == {"not found"}
    assert {repr(getattr(error, "details", None)) for error in errors} == {"None"}


@pytest.mark.asyncio
async def test_check_request_reader_manage_access_forbidden_nothing_changed(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "eng.user")
    group_id = store.group_id("Engineering")
    grants_before = await store.caller_grants(access.caller)
    key_before = await store.load_key(store.key_id("eng.user"))
    request = AccessRequest(
        Action.MANAGE_ACCESS,
        narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_INTERNAL)})),
    )

    with pytest.raises(HarborAuthError) as raised:
        await _service(store).check_request(access, request)

    assert raised.value.forbidden is True
    assert str(raised.value) == "forbidden"
    assert await store.caller_grants(access.caller) == grants_before
    assert await store.load_key(store.key_id("eng.user")) == key_before
    assert group_id in grants_before[0]
    assert store.calls["locate"] == 1
    assert store.calls["document_facts"] == 0


@pytest.mark.asyncio
async def test_check_request_no_group_search_gives_nothing_scope(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "nogroup.user")

    context = await _service(store).check_request(access, AccessRequest(Action.SEARCH))

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.NOTHING
    assert context.tenant_id == CBTW
    assert context.principal_id == access.caller.principal_id


@pytest.mark.asyncio
async def test_check_request_hr_search_scope_is_cpm_and_rhr(store: InMemoryAccessStore) -> None:
    access = await _access(store, "hr.user")

    context = await _service(store).check_request(access, AccessRequest(Action.SEARCH))

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.PARTIAL
    assert context.scope.source_ids == {canary_source_id("cpm"), canary_source_id("rhr")}
    assert store.calls["locate"] == 0


@pytest.mark.asyncio
async def test_check_request_hr_naming_partly_covered_project_gets_cpm_and_rhr(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "hr.user")
    request = AccessRequest(
        Action.SEARCH,
        narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)})),
    )

    context = await _service(store).check_request(access, request)

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.PARTIAL
    assert context.scope.project_ids == frozenset()
    assert context.scope.source_ids == {canary_source_id("cpm"), canary_source_id("rhr")}


@pytest.mark.asyncio
async def test_check_request_ungranted_item_with_admin_action_is_not_found_not_forbidden(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "hr.user")
    request = AccessRequest(
        Action.MANAGE_ACCESS,
        narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_INTERNAL)})),
    )

    with pytest.raises(HarborNotFoundError):
        await _service(store).check_request(access, request)


@pytest.mark.asyncio
@pytest.mark.parametrize("project_key", ["prj_random", PROJECT_A])
async def test_check_request_reader_admin_action_on_missing_or_foreign_project_is_not_found(
    project_key: str, store: InMemoryAccessStore
) -> None:
    access = await _access(store, "tenantb.user")
    request = AccessRequest(
        Action.MANAGE_ACCESS,
        narrowing=Narrowing(project_ids=frozenset({ProjectId(project_key)})),
    )

    with pytest.raises(HarborNotFoundError):
        await _service(store).check_request(access, request)


@pytest.mark.asyncio
async def test_check_request_reader_admin_action_on_named_source_is_forbidden(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "eng.user")
    request = AccessRequest(
        Action.MANAGE_ACCESS,
        narrowing=Narrowing(source_ids=frozenset({canary_source_id("arch")})),
    )

    with pytest.raises(HarborAuthError) as raised:
        await _service(store).check_request(access, request)

    assert raised.value.forbidden is True


@pytest.mark.asyncio
async def test_check_request_no_group_admin_action_with_nothing_named_is_not_found(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "nogroup.user")

    with pytest.raises(HarborNotFoundError):
        await _service(store).check_request(access, AccessRequest(Action.MANAGE_ACCESS))


@pytest.mark.asyncio
async def test_check_request_narrowing_uses_one_locate_call(store: InMemoryAccessStore) -> None:
    access = await _access(store, "hr.user")
    request = AccessRequest(
        Action.SEARCH,
        narrowing=Narrowing(
            project_ids=frozenset({canary_project_id(PROJECT_A)}),
            source_ids=frozenset({canary_source_id("cpm")}),
        ),
    )

    await _service(store).check_request(access, request)

    assert store.calls["locate"] == 1


@pytest.mark.asyncio
async def test_check_request_all_mode_without_tenant_requires_tenant(
    store: InMemoryAccessStore,
) -> None:
    base = await _access(store, "acl.admin")
    all_grant = Grant(
        new_grant_id(),
        store.group_id("ACL-Admins"),
        ResourceRef(TenantId(CBTW), all_tenants=True),
        GrantRole.ADMIN,
    )
    access = CallerAccess(
        caller=base.caller,
        key_id=base.key_id,
        group_ids=base.group_ids,
        grants=(all_grant,),
        key_expires_at=base.key_expires_at,
    )
    service = _service(store)

    with pytest.raises(TenantRequiredError):
        await service.check_request(access, AccessRequest(Action.SEARCH))
    context = await service.check_request(
        access, AccessRequest(Action.SEARCH, tenant_id=TenantId(TENANT_B))
    )

    assert context.tenant_id == TENANT_B
    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.TENANT


@pytest.mark.asyncio
async def test_check_request_admin_manage_access_naming_project_is_allowed(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "acl.admin")
    request = AccessRequest(
        Action.MANAGE_ACCESS,
        narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)})),
    )

    context = await _service(store).check_request(access, request)

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.PARTIAL
    assert context.scope.project_ids == {canary_project_id(PROJECT_A)}
    assert in_scope(
        context.scope, SourceLabels(CBTW, canary_project_id(PROJECT_A), canary_source_id("cpm"))
    )


@pytest.mark.asyncio
async def test_check_request_admin_manage_access_naming_nothing_gets_tenant_scope(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "acl.admin")

    context = await _service(store).check_request(access, AccessRequest(Action.MANAGE_ACCESS))

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.TENANT
    assert context.tenant_id == CBTW


@pytest.mark.asyncio
async def test_check_request_ingestor_may_run_ingestion_on_granted_source_only(
    store: InMemoryAccessStore,
) -> None:
    base = await _access(store, "hr.user")
    ingestor = CallerAccess(
        caller=base.caller,
        key_id=base.key_id,
        group_ids=base.group_ids,
        grants=(
            Grant(
                new_grant_id(),
                store.group_id("HR"),
                ResourceRef(TenantId(CBTW), canary_project_id(PROJECT_A), canary_source_id("cpm")),
                GrantRole.INGESTOR,
            ),
        ),
        key_expires_at=base.key_expires_at,
    )
    service = _service(store)

    context = await service.check_request(
        ingestor,
        AccessRequest(
            Action.RUN_INGESTION,
            narrowing=Narrowing(source_ids=frozenset({canary_source_id("cpm")})),
        ),
    )
    with pytest.raises(HarborNotFoundError):
        await service.check_request(
            ingestor,
            AccessRequest(
                Action.RUN_INGESTION,
                narrowing=Narrowing(source_ids=frozenset({canary_source_id("rhr")})),
            ),
        )

    assert context.scope is not None
    assert context.scope.source_ids == {canary_source_id("cpm")}


@pytest.mark.asyncio
async def test_check_request_locate_unavailable_raises_unavailable(
    store: InMemoryAccessStore,
) -> None:
    access = await _access(store, "hr.user")
    store.fail = True
    request = AccessRequest(
        Action.SEARCH,
        narrowing=Narrowing(source_ids=frozenset({canary_source_id("cpm")})),
    )

    with pytest.raises(HarborAuthorizationUnavailableError):
        await _service(store).check_request(access, request)
