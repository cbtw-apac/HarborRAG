"""Every AccessAdminStore finds the grants that name a project or a source, and writes nothing."""

from __future__ import annotations

from datetime import timedelta

import pytest

from harborrag_core.schemas.ids import GrantId, TenantId, new_grant_id
from harborrag_core.security.access_admin import AuditActor, NewGrant
from harborrag_core.security.canary_corpus import (
    CANARY_ISSUED_AT,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import Grant, GrantRole, ResourceRef

from .conftest import AdminWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

TENANT_A_ID = TenantId(TENANT_A)
TENANT_B_ID = TenantId(TENANT_B)
AT = CANARY_ISSUED_AT + timedelta(days=1)
OPERATOR = AuditActor.system("test-operator")


async def _listed_grant_ids(world: AdminWorld, *, project: str) -> list[GrantId]:
    """Return the grant IDs of the TENANT_A grants that name ``project``, sorted, from the listing."""
    page = await world.store.list_grants(TENANT_A_ID, group_id=None, limit=100, after=None)
    return sorted(
        grant.grant_id
        for grant in page.items
        if grant.target.project_id == canary_project_id(project)
    )


async def test_grants_naming_lists_project_and_source_grants(admin_world: AdminWorld) -> None:
    """Kills the mutants that miss a source or project grant, or answer across tenants.

    A source asks for the grants on it. A project asks for the grants on it and on any of
    its sources, sorted. A tenant grant never names one, and a project of another tenant
    has none.
    """
    store = admin_world.store
    project_a = canary_project_id(PROJECT_A)
    b_grant = Grant(
        new_grant_id(),
        admin_world.group_id("B-Staff"),
        ResourceRef(TENANT_B_ID, canary_project_id(PROJECT_B)),
        GrantRole.READER,
    )
    await store.apply(NewGrant(b_grant), actor=OPERATOR, at=AT)

    recruiting = await store.grants_naming(
        TENANT_A_ID, project_id=project_a, source_id=canary_source_id("recruiting")
    )
    finance = await store.grants_naming(
        TENANT_A_ID, project_id=project_a, source_id=canary_source_id("finance")
    )
    whole_project = await store.grants_naming(TENANT_A_ID, project_id=project_a)
    internal = await store.grants_naming(
        TENANT_A_ID, project_id=canary_project_id(PROJECT_INTERNAL)
    )
    foreign = await store.grants_naming(TENANT_A_ID, project_id=canary_project_id(PROJECT_B))
    own_tenant_of_b = await store.grants_naming(
        TENANT_B_ID, project_id=canary_project_id(PROJECT_B)
    )

    assert len(recruiting) == 2
    assert finance == ()
    assert len(whole_project) == 5
    assert list(whole_project) == await _listed_grant_ids(admin_world, project=PROJECT_A)
    assert list(internal) == await _listed_grant_ids(admin_world, project=PROJECT_INTERNAL)
    assert len(internal) == 1
    assert set(recruiting) <= set(whole_project)
    assert list(recruiting) == sorted(recruiting)
    assert foreign == ()
    assert own_tenant_of_b == (b_grant.grant_id,)


async def test_grants_naming_writes_nothing(admin_world: AdminWorld) -> None:
    """Kills the mutant that audits or writes while it only reads."""
    counts = await admin_world.row_counts()

    await admin_world.store.grants_naming(TENANT_A_ID, project_id=canary_project_id(PROJECT_A))

    assert await admin_world.row_counts() == counts
