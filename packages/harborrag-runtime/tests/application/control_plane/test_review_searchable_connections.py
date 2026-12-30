"""A reader's connection chips list only the connections its access scope covers (SEC-6)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.domain.project import Project
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security import AccessScope, ScopeCoverage
from harborrag_core.security.access_rules import NOT_FOUND_MESSAGE
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey
from harborrag_runtime.testing.connection_fakes import (
    JIRA_WRITE,
    ConnectionWorld,
    connection_world,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

_ACME = TenantId("acme")
_PROJECTS = [
    Project(id="demo", name="DEMO", collection="demo", tenant_id="acme"),
    Project(id="other", name="Other", collection="other", tenant_id="acme"),
]
_DEMO_CONNECTIONS = ("demo-tickets", "demo-wiki", "demo-files")


async def _world() -> ConnectionWorld:
    """Return a world with three connections in ``demo`` and one in ``other``."""
    world = connection_world(_PROJECTS)
    keys = [ConnectionKey("acme", "demo", name) for name in _DEMO_CONNECTIONS]
    for key in [*keys, ConnectionKey("acme", "other", "other-notes")]:
        await world.service.put(
            key, replace(JIRA_WRITE, name=f"DEMO {key.connection_id}"), actor="u_alex"
        )
    return world


async def _source_id(world: ConnectionWorld, project_id: str, connection_id: str) -> SourceId:
    """Return the source ID the service gave a connection."""
    connection = await world.service.stored(ConnectionKey("acme", project_id, connection_id))
    return SourceId(connection.id)


def _sources(*source_ids: SourceId) -> AccessScope:
    """Return a scope of ``acme`` that covers only ``source_ids``."""
    return AccessScope(
        tenant_id=_ACME, coverage=ScopeCoverage.PARTIAL, source_ids=frozenset(source_ids)
    )


async def _refs(world: ConnectionWorld, scope: AccessScope) -> list[str]:
    """Return the refs of the chips ``scope`` gets in project ``demo``, sorted."""
    chips = await world.service.searchable(tenant_id="acme", project_id="demo", scope=scope)
    return sorted(chip["connection_ref"] for chip in chips)


async def test_searchable_lists_only_connections_whose_source_the_scope_covers() -> None:
    """A scope of one source lists that source's connection and no other.

    Mutant killed: no filter, which lists every connection of the project.
    """
    world = await _world()
    tickets = await _source_id(world, "demo", "demo-tickets")

    assert await _refs(world, _sources(tickets)) == ["demo/demo-tickets"]


@pytest.mark.parametrize(
    "scope",
    [
        AccessScope.whole_tenant(_ACME),
        AccessScope(
            tenant_id=_ACME,
            coverage=ScopeCoverage.PARTIAL,
            project_ids=frozenset({ProjectId("demo")}),
        ),
    ],
    ids=["tenant", "project"],
)
async def test_searchable_lists_every_connection_of_a_covered_project(scope: AccessScope) -> None:
    """A scope of the tenant or the project lists every connection, ingested or not.

    Mutant killed: only the scope's sources checked, so a tenant or project grant lists
    nothing.
    """
    world = await _world()

    assert await _refs(world, scope) == [f"demo/{name}" for name in sorted(_DEMO_CONNECTIONS)]


async def test_searchable_hides_a_connection_being_deleted() -> None:
    """A connection whose removal has started is not offered as a chip.

    Mutant killed: the ``deleting`` status not filtered out.
    """
    world = await _world()
    wiki = await world.service.stored(ConnectionKey("acme", "demo", "demo-wiki"))
    await world.control_plane.connections.set_status(
        tenant_id="acme", source_key=wiki.source_key, status="deleting"
    )

    assert await _refs(world, AccessScope.whole_tenant(_ACME)) == [
        "demo/demo-files",
        "demo/demo-tickets",
    ]


@pytest.mark.parametrize(
    "case",
    ["nothing", "other_project_source", "other_tenant"],
)
async def test_searchable_refuses_a_project_the_scope_reaches_nowhere(case: str) -> None:
    """A scope that covers none of the project answers not found, naming nothing.

    Mutants killed: the project check removed, so an empty list confirms that the project
    exists; the scope's tenant left out of the check, so another tenant's whole-tenant
    scope passes.
    """
    world = await _world()
    scopes = {
        "nothing": AccessScope.nothing(_ACME),
        "other_project_source": _sources(await _source_id(world, "other", "other-notes")),
        "other_tenant": AccessScope.whole_tenant(TenantId("globex")),
    }

    with pytest.raises(HarborNotFoundError) as refused:
        await world.service.searchable(tenant_id="acme", project_id="demo", scope=scopes[case])

    assert str(refused.value) == NOT_FOUND_MESSAGE


async def test_searchable_refuses_an_unknown_project_with_the_same_message() -> None:
    """An unknown project answers the same not found as a project outside the scope.

    Mutant killed: the old ``project '<id>' not found`` message, which tells an unknown
    project from one outside the scope.
    """
    world = await _world()

    with pytest.raises(HarborNotFoundError) as refused:
        await world.service.searchable(
            tenant_id="acme", project_id="prj_random", scope=AccessScope.whole_tenant(_ACME)
        )

    assert str(refused.value) == NOT_FOUND_MESSAGE
