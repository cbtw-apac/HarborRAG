"""Grants, callers and the access scope."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from harborrag_core.schemas.ids import GroupId, ProjectId, SourceId, TenantId, UserId
from harborrag_core.security import (
    AccessContext,
    AccessScope,
    Caller,
    CallerKind,
    GrantRole,
    ResourceRef,
    ScopeCoverage,
    covers,
    reaches,
)
from harborrag_core.security.grants import ROLE_RANK

pytestmark = [pytest.mark.unit, pytest.mark.acl]

T = TenantId("tenant-a")
T2 = TenantId("tenant-b")
P = ProjectId("proj-1")
P2 = ProjectId("proj-2")
S = SourceId("src-1")
S2 = SourceId("src-2")
PINNED_PARTIAL_FINGERPRINT = "39702cd0f523c34cc816ede40e4c943b2a381100b2c1dfa77e675c5baaaf5dce"
"""The fingerprint of the partial scope on ``T`` that names project ``P`` and source ``S``."""


def test_role_rank_orders_reader_below_ingestor_below_admin() -> None:
    """Role ranks order reader below ingestor below admin."""
    assert ROLE_RANK[GrantRole.READER] < ROLE_RANK[GrantRole.INGESTOR] < ROLE_RANK[GrantRole.ADMIN]


def test_resource_ref_source_without_project_rejected() -> None:
    """A resource reference naming a source but no project is rejected."""
    with pytest.raises(ValueError):
        ResourceRef(T, source_id=S)


def test_resource_ref_all_tenants_with_project_rejected() -> None:
    """A resource reference that spans all tenants and also names a project is rejected."""
    with pytest.raises(ValueError):
        ResourceRef(T, project_id=P, all_tenants=True)


def test_caller_principal_id() -> None:
    """A caller's principal ID is the kind prefix and ID, user or group."""
    user = Caller(CallerKind.USER, UserId("usr_1"), T)
    service = Caller(CallerKind.SERVICE, GroupId("grp_1"), T)

    assert user.principal_id == "user:usr_1"
    assert service.principal_id == "group:grp_1"


@pytest.mark.parametrize(
    ("target", "resource", "expected"),
    [
        (ResourceRef(T), ResourceRef(T, P, S), True),
        (ResourceRef(T, P), ResourceRef(T, P, S), True),
        (ResourceRef(T, P), ResourceRef(T, P2, S2), False),
        (ResourceRef(T, P, S), ResourceRef(T, P, S), True),
        (ResourceRef(T, P, S), ResourceRef(T, P), False),
        (ResourceRef(T, P, S), ResourceRef(T, P, S2), False),
        (ResourceRef(T), ResourceRef(T2, P, S), False),
        (ResourceRef(T, all_tenants=True), ResourceRef(T2, P, S), True),
    ],
)
def test_covers(target: ResourceRef, resource: ResourceRef, *, expected: bool) -> None:
    """A target covers a resource only if it is the same or an ancestor, or spans all tenants."""
    assert covers(target, resource) is expected


def test_reaches_finds_grant_beneath_target() -> None:
    """A grant on a source reaches the project that contains it."""
    assert reaches(ResourceRef(T, P, S), ResourceRef(T, P))


def test_partial_scope_without_ids_rejected() -> None:
    """A partial access scope with no project or source IDs is rejected."""
    with pytest.raises(ValidationError):
        AccessScope(tenant_id=T, coverage=ScopeCoverage.PARTIAL)


@pytest.mark.parametrize("coverage", [ScopeCoverage.TENANT, ScopeCoverage.NOTHING])
def test_tenant_scope_with_ids_rejected(coverage: ScopeCoverage) -> None:
    """A whole-tenant or empty scope that lists project IDs is rejected."""
    with pytest.raises(ValidationError):
        AccessScope(tenant_id=T, coverage=coverage, project_ids=frozenset({P}))


def test_scope_fingerprint_ignores_order_and_separates_tenants() -> None:
    """A scope's fingerprint ignores ID order and differs between tenants."""
    first = AccessScope(
        tenant_id=T,
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset({P, P2}),
        source_ids=frozenset({S, S2}),
    )
    second = AccessScope(
        tenant_id=T,
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset({P2, P}),
        source_ids=frozenset({S2, S}),
    )
    other_tenant = first.model_copy(update={"tenant_id": T2})

    assert first.fingerprint() == second.fingerprint()
    assert first.fingerprint() != other_tenant.fingerprint()
    assert AccessScope.nothing(T).fingerprint() != AccessScope.whole_tenant(T).fingerprint()


def test_scope_fingerprint_matches_its_pinned_value() -> None:
    """A fixed partial scope keeps the digest that replay claims already store.

    The digest is the SHA-256 of ``["tenant-a","partial",["proj-1"],["src-1"]]``. Mutant
    killed: separators changed in ``fingerprint``, which would make every replay record
    still in flight answer 422.
    """
    scope = AccessScope(
        tenant_id=T,
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset({P}),
        source_ids=frozenset({S}),
    )

    assert scope.fingerprint() == PINNED_PARTIAL_FINGERPRINT


def test_system_context_has_whole_tenant_scope() -> None:
    """A system access context carries the whole-tenant scope."""
    assert AccessContext.system(T).scope == AccessScope.whole_tenant(T)


def test_access_context_scope_defaults_to_none() -> None:
    """An access context built without a scope has none."""
    assert AccessContext(principal_id="user:usr_1", tenant_id=T).scope is None


@pytest.mark.parametrize(
    ("target", "resource", "expected"),
    [
        (ResourceRef(T, P), ResourceRef(T, P, S), True),
        (ResourceRef(T, P, S), ResourceRef(T, P), True),
        (ResourceRef(T, P, S), ResourceRef(T, P2), False),
        (ResourceRef(T, P, S), ResourceRef(T, P, S2), False),
        (ResourceRef(T), ResourceRef(T2, P), False),
        (ResourceRef(T2, P), ResourceRef(T), False),
    ],
)
def test_reaches_works_in_both_directions(
    target: ResourceRef, resource: ResourceRef, *, expected: bool
) -> None:
    """A grant reaches a resource that is above or below it, and not an unrelated one."""
    assert reaches(target, resource) is expected
