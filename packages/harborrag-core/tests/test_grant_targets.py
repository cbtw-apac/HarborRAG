"""Grant targets, roles and callers, and the canary corpus's reserved tenants."""

from __future__ import annotations

import pytest

from harborrag_core.schemas.ids import GroupId, ProjectId, SourceId, TenantId, UserId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    CanaryGrant,
    canary_project_id,
    canary_source_id,
    grant_target,
    is_test_tenant,
)
from harborrag_core.security.grants import (
    ROLE_RANK,
    Caller,
    CallerKind,
    GrantRole,
    ResourceRef,
    covers,
    reaches,
)

pytestmark = pytest.mark.unit

_TENANT = ResourceRef(TenantId("acme"))
_PROJECT = ResourceRef(TenantId("acme"), ProjectId("p1"))
_SOURCE = ResourceRef(TenantId("acme"), ProjectId("p1"), SourceId("s1"))
_ALL = ResourceRef(TenantId("home"), all_tenants=True)


@pytest.mark.parametrize(
    ("target", "resource", "covered"),
    [
        pytest.param(_ALL, _SOURCE, True, id="all-covers-another-tenant"),
        pytest.param(_TENANT, _SOURCE, True, id="tenant-covers-its-source"),
        pytest.param(_PROJECT, _SOURCE, True, id="project-covers-its-source"),
        pytest.param(_SOURCE, _SOURCE, True, id="source-covers-itself"),
        pytest.param(_SOURCE, _PROJECT, False, id="source-not-its-project"),
        pytest.param(_PROJECT, _TENANT, False, id="project-not-its-tenant"),
        pytest.param(_TENANT, _ALL, False, id="tenant-not-all"),
        pytest.param(
            _TENANT, ResourceRef(TenantId("other"), ProjectId("p1")), False, id="other-tenant"
        ),
        pytest.param(
            _PROJECT, ResourceRef(TenantId("acme"), ProjectId("p2")), False, id="other-project"
        ),
        pytest.param(
            _SOURCE,
            ResourceRef(TenantId("acme"), ProjectId("p1"), SourceId("s2")),
            False,
            id="other-source",
        ),
    ],
)
def test_covers_follows_the_tenant_project_source_tree(
    target: ResourceRef, resource: ResourceRef, *, covered: bool
) -> None:
    """A target covers what sits at or below it, and an ALL target covers everything."""
    assert covers(target, resource) is covered


def test_reaches_holds_in_both_directions_and_only_along_one_branch() -> None:
    """A source reaches its tenant as the tenant reaches it; another project reaches neither."""
    other_project = ResourceRef(TenantId("acme"), ProjectId("p2"))

    assert reaches(_SOURCE, _TENANT) and reaches(_TENANT, _SOURCE)
    assert not reaches(_SOURCE, other_project)
    assert not reaches(other_project, _SOURCE)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        pytest.param({"source_id": SourceId("s1")}, "needs a project", id="source-without-project"),
        pytest.param(
            {"all_tenants": True, "project_id": ProjectId("p1")},
            "cannot name a project",
            id="all-with-project",
        ),
        pytest.param(
            {"all_tenants": True, "project_id": ProjectId("p1"), "source_id": SourceId("s1")},
            "cannot name a project",
            id="all-with-source",
        ),
    ],
)
def test_resource_ref_refuses_a_shape_the_schema_refuses(
    fields: dict[str, object], message: str
) -> None:
    """The value refuses what ``acl_grants``' checks refuse, before any write."""
    with pytest.raises(ValueError, match=message):
        ResourceRef(TenantId("acme"), **fields)  # type: ignore[arg-type]


def test_role_rank_orders_every_role_from_reader_to_admin() -> None:
    """Every role has a rank, and reader < ingestor < admin."""
    assert set(ROLE_RANK) == set(GrantRole)
    assert ROLE_RANK[GrantRole.READER] < ROLE_RANK[GrantRole.INGESTOR] < ROLE_RANK[GrantRole.ADMIN]


@pytest.mark.parametrize(
    ("kind", "caller_id", "principal"),
    [
        (CallerKind.USER, UserId("usr_1"), "user:usr_1"),
        (CallerKind.SERVICE, GroupId("grp_1"), "group:grp_1"),
    ],
)
def test_caller_principal_id_names_its_kind(
    kind: CallerKind, caller_id: UserId | GroupId, principal: str
) -> None:
    """A person is ``user:<id>`` and a service group ``group:<id>``."""
    assert Caller(kind, caller_id, TenantId("acme")).principal_id == principal


def test_is_test_tenant_needs_the_prefix_and_a_corpus_tenant() -> None:
    """Only the corpus's own ``CANARY-`` tenants are test tenants."""
    assert is_test_tenant(TENANT_A)
    assert is_test_tenant(TENANT_B)
    assert not is_test_tenant("CANARY-UNKNOWN")
    assert not is_test_tenant(TENANT_A.removeprefix("CANARY-"))


@pytest.mark.parametrize(
    ("grant", "target"),
    [
        pytest.param(
            CanaryGrant("B-Staff", GrantRole.READER, TENANT_B),
            ResourceRef(TenantId(TENANT_B)),
            id="tenant",
        ),
        pytest.param(
            CanaryGrant("Engineering", GrantRole.READER, TENANT_A, project_key=PROJECT_INTERNAL),
            ResourceRef(TenantId(TENANT_A), canary_project_id(PROJECT_INTERNAL)),
            id="project",
        ),
        pytest.param(
            CanaryGrant("HR", GrantRole.READER, TENANT_A, source_key="employees"),
            ResourceRef(
                TenantId(TENANT_A), canary_project_id(PROJECT_A), canary_source_id("employees")
            ),
            id="source-under-its-project",
        ),
    ],
)
def test_grant_target_names_the_project_of_a_source_grant(
    grant: CanaryGrant, target: ResourceRef
) -> None:
    """A source grant's target carries the source's project, as the schema requires."""
    assert grant_target(CANARY_CORPUS, grant) == target
