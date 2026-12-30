"""Access service request checks for tenant and source scoping."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    HarborValidationError,
    TenantRequiredError,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import ProjectId, TenantId, new_grant_id
from harborrag_core.security.access_rules import Action, Narrowing, in_scope
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.context import ScopeCoverage
from harborrag_core.security.grants import CallerAccess, Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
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
    """An in-memory access store built from the canary corpus."""
    built, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    return built


@pytest.mark.asyncio
async def test_check_request_out_of_scope_targets_raise_identical_not_found(
    store: InMemoryAccessStore,
) -> None:
    """A foreign tenant, an unknown project and an ungranted one raise the same not-found error."""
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
    """A reader managing access is forbidden, and its grants and key are unchanged."""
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
    """A user in no group may search but gets a scope that covers nothing."""
    access = await _access(store, "nogroup.user")

    context = await _service(store).check_request(access, AccessRequest(Action.SEARCH))

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.NOTHING
    assert context.tenant_id == TENANT_A
    assert context.principal_id == access.caller.principal_id


@pytest.mark.asyncio
async def test_check_request_hr_search_scope_is_employees_and_recruiting(
    store: InMemoryAccessStore,
) -> None:
    """An HR user's search scope is the EMPLOYEES and RECRUITING sources, found without a locate call."""
    access = await _access(store, "hr.user")

    context = await _service(store).check_request(access, AccessRequest(Action.SEARCH))

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.PARTIAL
    assert context.scope.source_ids == {
        canary_source_id("employees"),
        canary_source_id("recruiting"),
    }
    assert store.calls["locate"] == 0


@pytest.mark.asyncio
async def test_check_request_hr_naming_partly_covered_project_gets_employees_and_recruiting(
    store: InMemoryAccessStore,
) -> None:
    """A partly covered project named gives the HR user only the EMPLOYEES and RECRUITING sources."""
    access = await _access(store, "hr.user")
    request = AccessRequest(
        Action.SEARCH,
        narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)})),
    )

    context = await _service(store).check_request(access, request)

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.PARTIAL
    assert context.scope.project_ids == frozenset()
    assert context.scope.source_ids == {
        canary_source_id("employees"),
        canary_source_id("recruiting"),
    }


@pytest.mark.asyncio
async def test_check_request_ungranted_item_with_admin_action_is_not_found_not_forbidden(
    store: InMemoryAccessStore,
) -> None:
    """An admin action on a project the caller has no grant in answers not found, not forbidden."""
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
    """An admin action on a missing or foreign project answers not found for a reader."""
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
    """An admin action on a source the reader can read is forbidden, not not-found."""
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
    """An admin action by a user with no grants and nothing named answers not found."""
    access = await _access(store, "nogroup.user")

    with pytest.raises(HarborNotFoundError):
        await _service(store).check_request(access, AccessRequest(Action.MANAGE_ACCESS))


@pytest.mark.asyncio
async def test_check_request_narrowing_uses_one_locate_call(store: InMemoryAccessStore) -> None:
    """A request naming both a project and a source makes one locate call."""
    access = await _access(store, "hr.user")
    request = AccessRequest(
        Action.SEARCH,
        narrowing=Narrowing(
            project_ids=frozenset({canary_project_id(PROJECT_A)}),
            source_ids=frozenset({canary_source_id("employees")}),
        ),
    )

    await _service(store).check_request(access, request)

    assert store.calls["locate"] == 1


@pytest.mark.asyncio
async def test_check_request_all_mode_without_tenant_requires_tenant(
    store: InMemoryAccessStore,
) -> None:
    """An all-tenants admin must name a tenant, then gets that tenant's whole scope."""
    base = await _access(store, "acl.admin")
    all_grant = Grant(
        new_grant_id(),
        store.group_id("ACL-Admins"),
        ResourceRef(TenantId(TENANT_A), all_tenants=True),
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


def _all_mode_access(base: CallerAccess, store: InMemoryAccessStore) -> CallerAccess:
    all_grant = Grant(
        new_grant_id(),
        store.group_id("ACL-Admins"),
        ResourceRef(TenantId(TENANT_A), all_tenants=True),
        GrantRole.ADMIN,
    )
    return CallerAccess(
        caller=base.caller,
        key_id=base.key_id,
        group_ids=base.group_ids,
        grants=(all_grant,),
        key_expires_at=base.key_expires_at,
    )


@pytest.mark.asyncio
async def test_check_request_all_mode_unknown_tenant_not_found_identically(
    store: InMemoryAccessStore,
) -> None:
    """Kills the mutant with no tenant check, which scopes a tenant that does not exist."""
    access = _all_mode_access(await _access(store, "acl.admin"), store)
    service = _service(store)

    with pytest.raises(HarborNotFoundError) as unknown_tenant:
        await service.check_request(
            access, AccessRequest(Action.SEARCH, tenant_id=TenantId("CANARY-NOPE"))
        )
    assert store.calls["locate"] == 1
    reference = await _access(store, "hr.user")
    with pytest.raises(HarborNotFoundError) as unknown_project:
        await service.check_request(
            reference,
            AccessRequest(
                Action.SEARCH,
                narrowing=Narrowing(project_ids=frozenset({ProjectId("prj_random")})),
            ),
        )

    first, second = unknown_tenant.value, unknown_project.value
    assert type(first) is type(second)
    assert str(first) == str(second)
    assert first.args == second.args
    assert vars(first) == vars(second)


@pytest.mark.asyncio
@pytest.mark.parametrize("key_name", ["acl.admin", "hr.user"])
@pytest.mark.parametrize(
    "tenant_id",
    ["", " ", "CANARY TENANT", " CANARY-TENANT-B", "*", "__platform__", "T" * 129, "CANARY\x00"],
    ids=["empty", "blank", "inner_space", "padded", "wildcard", "platform", "too_long", "nul"],
)
async def test_check_request_malformed_tenant_is_invalid_before_any_store_read(
    store: InMemoryAccessStore, key_name: str, tenant_id: str
) -> None:
    """A tenant ID that names no tenant is the caller's mistake, whatever the caller reaches.

    Kills: the ID passed on for an all-tenants caller, which reads the store with it and
    fails a blank one as a server error; the refusal without its field; the value quoted.
    """
    base = await _access(store, key_name)
    access = _all_mode_access(base, store) if key_name == "acl.admin" else base
    reads_before = sum(store.calls.values())

    with pytest.raises(HarborValidationError) as raised:
        await _service(store).check_request(
            access, AccessRequest(Action.SEARCH, tenant_id=TenantId(tenant_id))
        )

    assert raised.value.details == {"field": "tenant_id"}
    assert sum(store.calls.values()) == reads_before
    assert "CANARY" not in str(raised.value)


@pytest.mark.asyncio
async def test_check_request_all_mode_foreign_tenant_with_narrowing_is_one_locate(
    store: InMemoryAccessStore,
) -> None:
    """Kills the mutant that locates the tenant in a second call (G6 allows two round-trips)."""
    access = _all_mode_access(await _access(store, "acl.admin"), store)
    request = AccessRequest(
        Action.SEARCH,
        tenant_id=TenantId(TENANT_B),
        narrowing=Narrowing(project_ids=frozenset({canary_project_id("canary-project-b")})),
    )

    await _service(store).check_request(access, request)

    assert store.calls["locate"] == 1
    assert store.calls["load_key"] <= 1


@pytest.mark.asyncio
async def test_check_request_own_tenant_search_makes_no_locate(
    store: InMemoryAccessStore,
) -> None:
    """Kills the mutant that locates the tenant even for the caller's own tenant."""
    access = await _access(store, "hr.user")

    await _service(store).check_request(
        access, AccessRequest(Action.SEARCH, tenant_id=TenantId(TENANT_A))
    )

    assert store.calls["locate"] == 0


@pytest.mark.asyncio
async def test_check_request_admin_manage_access_naming_project_is_allowed(
    store: InMemoryAccessStore,
) -> None:
    """A tenant admin naming a project to manage gets a scope limited to that project."""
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
        context.scope,
        SourceLabels(TENANT_A, canary_project_id(PROJECT_A), canary_source_id("employees")),
    )


@pytest.mark.asyncio
async def test_check_request_admin_manage_access_naming_nothing_gets_tenant_scope(
    store: InMemoryAccessStore,
) -> None:
    """A tenant admin managing access without naming anything gets the whole-tenant scope."""
    access = await _access(store, "acl.admin")

    context = await _service(store).check_request(access, AccessRequest(Action.MANAGE_ACCESS))

    assert context.scope is not None
    assert context.scope.coverage is ScopeCoverage.TENANT
    assert context.tenant_id == TENANT_A


@pytest.mark.asyncio
async def test_check_request_ingestor_may_run_ingestion_on_granted_source_only(
    store: InMemoryAccessStore,
) -> None:
    """An ingestor may run ingestion on its granted source and gets not found for others."""
    base = await _access(store, "hr.user")
    ingestor = CallerAccess(
        caller=base.caller,
        key_id=base.key_id,
        group_ids=base.group_ids,
        grants=(
            Grant(
                new_grant_id(),
                store.group_id("HR"),
                ResourceRef(
                    TenantId(TENANT_A), canary_project_id(PROJECT_A), canary_source_id("employees")
                ),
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
            narrowing=Narrowing(source_ids=frozenset({canary_source_id("employees")})),
        ),
    )
    with pytest.raises(HarborNotFoundError):
        await service.check_request(
            ingestor,
            AccessRequest(
                Action.RUN_INGESTION,
                narrowing=Narrowing(source_ids=frozenset({canary_source_id("recruiting")})),
            ),
        )

    assert context.scope is not None
    assert context.scope.source_ids == {canary_source_id("employees")}


@pytest.mark.asyncio
async def test_check_request_locate_unavailable_raises_unavailable(
    store: InMemoryAccessStore,
) -> None:
    """A store outage while locating the named source raises the authorization-unavailable error."""
    access = await _access(store, "hr.user")
    store.fail = True
    request = AccessRequest(
        Action.SEARCH,
        narrowing=Narrowing(source_ids=frozenset({canary_source_id("employees")})),
    )

    with pytest.raises(HarborAuthorizationUnavailableError):
        await _service(store).check_request(access, request)
