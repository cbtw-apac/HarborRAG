"""``resolve_scope`` gives one refusal for every source scope a turn may not filter on."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import ConnectionOutOfScopeError
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.context import AccessContext, AccessScope, ScopeCoverage
from harborrag_engine.chat.scope import SOURCE_SCOPE_FILTER, ConnectionSources, resolve_scope

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

TENANT = TenantId("ACME")
PROJECT_A = ProjectId("prj_a")
PROJECT_B = ProjectId("prj_b")
READABLE = SourceId("src_readable")
OTHER = SourceId("src_other")
CONNECTIONS = (
    ConnectionSources("prj_a/readable", READABLE, PROJECT_A, ("scope-readable",), published=True),
    ConnectionSources(
        "prj_a/unreadable",
        SourceId("src_unreadable"),
        PROJECT_A,
        ("scope-unreadable",),
        published=True,
    ),
    ConnectionSources("prj_b/other", OTHER, PROJECT_B, ("scope-other",), published=True),
)
"""Project A holds a readable and an unreadable connection; project B one readable one."""
ACCESS = AccessContext(
    principal_id="user:usr_reader",
    tenant_id=TENANT,
    scope=AccessScope(
        tenant_id=TENANT, coverage=ScopeCoverage.PARTIAL, source_ids=frozenset({READABLE, OTHER})
    ),
)
"""A reader of one source in each project, already narrowed to them."""


class _Catalog:
    """The connections of each project, as the control plane lists them."""

    async def project_connections(
        self, tenant_id: str, project_id: str
    ) -> tuple[ConnectionSources, ...]:
        """Return the connections of ``project_id``."""
        del tenant_id
        return tuple(
            connection for connection in CONNECTIONS if connection.project_id == project_id
        )


async def _resolve(source_scope_id: str) -> dict[str, object]:
    """Resolve a one-off turn on project A that filters on ``source_scope_id``."""
    scope = await resolve_scope(
        _Catalog(),
        access=ACCESS,
        projects=(PROJECT_A,),
        connections=(),
        filters={SOURCE_SCOPE_FILTER: source_scope_id},
    )
    return scope.filters


async def test_unreadable_missing_and_other_project_scopes_are_refused_alike() -> None:
    """Three source scopes the turn may not use give the identical refusal.

    They are an unreadable connection's scope in the named project, a scope that does not
    exist, and a readable connection's scope in another project. A readable scope of the
    named project narrows the turn to it, so the refusal is not a filter that refuses all.

    Kills the mutant: source scopes taken from every connection of the project
    (``_readable`` removed), so an unreadable connection's scope narrows the turn instead
    of being refused, and tells the caller that the scope exists.
    """
    refusals = []
    for source_scope_id in ("scope-unreadable", "scope-missing", "scope-other"):
        with pytest.raises(ConnectionOutOfScopeError) as raised:
            await _resolve(source_scope_id)
        refusals.append((type(raised.value), str(raised.value), raised.value.details))

    assert refusals == [refusals[0]] * 3
    assert await _resolve("scope-readable") == {SOURCE_SCOPE_FILTER: ["scope-readable"]}
