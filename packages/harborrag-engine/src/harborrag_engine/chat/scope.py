"""What a chat turn reads: the connections of its projects, narrowed by the caller.

A session reads its own project; a one-off question reads the projects it names; a
turn with neither reads the caller's whole scope. The caller's access is narrowed to the
named projects before any connection is looked up, then to the named connections' sources.
Retrieval is narrowed to the source scopes of the connections the caller may read, and a
scope with nothing published there fails before any model is called.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from harborrag_core.contracts.errors import (
    ConnectionOutOfScopeError,
    HarborNoIndexedContentError,
    HarborNotFoundError,
    HarborUnavailableError,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.control_plane import ConnectionRepositoryPort
from harborrag_core.schemas.ids import ProjectId, SourceId
from harborrag_core.security.access_rules import (
    NOT_FOUND_MESSAGE,
    LocatedResources,
    Narrowing,
    in_scope,
    narrow,
)
from harborrag_core.security.context import AccessContext, AccessScope
from harborrag_core.security.grants import ResourceRef
from harborrag_engine.security.decision import note_check_refusal

SOURCE_SCOPE_FILTER = "source_scope_id"


@dataclass(frozen=True, slots=True)
class ConnectionSources:
    """One connection's public ref, source, source scopes and published state.

    Attributes:
        ref: Public reference of the connection.
        source_id: Source the connection's documents are labelled with.
        project_id: Project that owns the connection.
        source_scope_ids: Source scopes the connection was ingested under.
        published: Whether any of its documents is published.
    """

    ref: str
    source_id: SourceId
    project_id: ProjectId
    source_scope_ids: tuple[str, ...]
    published: bool


class ConnectionCatalog(Protocol):
    """The connections of a project and the source scopes they were ingested under."""

    async def project_connections(
        self, tenant_id: str, project_id: str
    ) -> tuple[ConnectionSources, ...]:
        """Return every connection of ``project_id`` with its scopes and published state."""
        ...


class ConnectionIndex(Protocol):
    """Source scopes and published state of connections, keyed by their ``source_key``."""

    async def source_scope_ids_by_connection(
        self, *, tenant_id: str, connection_ids: Sequence[str]
    ) -> dict[str, list[str]]:
        """Return the source scope ids of each connection, keyed by ``source_key``."""
        ...

    async def published_connection_ids(
        self, *, tenant_id: str, connection_ids: Sequence[str]
    ) -> set[str]:
        """Return the ``source_key`` of every connection with a published document."""
        ...


class ControlPlaneConnectionCatalog:
    """``ConnectionCatalog`` over the control-plane connections and the ingestion records.

    A project costs three reads whatever its number of connections: the connections, their
    source scopes, and whether each has a published document.

    Args:
        connections: Returns the connection repository; raises when no control-plane
            database is configured.
        index: Returns the ingestion records read for source scopes and published state.
    """

    def __init__(
        self,
        connections: Callable[[], ConnectionRepositoryPort],
        index: Callable[[], Awaitable[ConnectionIndex]],
    ) -> None:
        self._connections = connections
        self._index = index

    async def project_connections(
        self, tenant_id: str, project_id: str
    ) -> tuple[ConnectionSources, ...]:
        """Return every connection of ``project_id`` with its scopes and published state.

        Args:
            tenant_id: The tenant the project belongs to.
            project_id: The project whose connections to read.

        Returns:
            Each connection with its source, project, source scopes and published state.

        Raises:
            HarborUnavailableError: No control-plane database is configured.
        """
        rows, _ = await self._connections().list(
            tenant_ids=frozenset({tenant_id}), project_id=project_id
        )
        if not rows:
            return ()
        keys = [row.source_key for row in rows]
        index = await self._index()
        scopes = await index.source_scope_ids_by_connection(
            tenant_id=tenant_id, connection_ids=keys
        )
        published = await index.published_connection_ids(tenant_id=tenant_id, connection_ids=keys)
        return tuple(
            ConnectionSources(
                ref=row.ref,
                source_id=SourceId(row.id),
                project_id=ProjectId(row.project_id),
                source_scope_ids=tuple(scopes.get(row.source_key, ())),
                published=row.source_key in published,
            )
            for row in rows
        )


@dataclass(frozen=True, slots=True)
class RetrievalScope:
    """The settings level, the evidence filters and the access one turn retrieves with.

    Attributes:
        access: The caller narrowed to the turn's projects and connections.
        project_id: The project whose settings level applies; ``None`` reads the tenant level.
        filters: The evidence filters, the source scopes included.
    """

    access: AccessContext
    project_id: str | None = None
    filters: dict[str, object] = field(default_factory=dict)


async def resolve_scope(
    catalog: ConnectionCatalog | None,
    *,
    access: AccessContext,
    projects: Sequence[str],
    connections: Sequence[str],
    filters: Mapping[str, object],
) -> RetrievalScope:
    """Narrow retrieval to the connections a turn may read.

    Every project, those of ``connections`` included, must already be narrowed into
    ``access``, so the catalog is read only for projects the caller may read.

    Args:
        catalog: Where the projects' connections are looked up.
        access: The caller, already narrowed to ``projects`` and the connections' projects.
        projects: The session's project, or a one-off question's projects; empty for
            the caller's whole scope.
        connections: Connection refs (``<project_id>/<connection_id>``) the caller
            narrows to; empty for every connection of ``projects``.
        filters: The caller's evidence filters.

    Returns:
        The settings level, the evidence filters with the source scopes, and the access
        narrowed to the named connections' sources.

    Raises:
        HarborNotFoundError: A connection does not exist, or lies outside the grants. The
            error is the same for every cause.
        ConnectionOutOfScopeError: A connection, or a ``source_scope_id`` filter, falls
            outside ``projects``.
        HarborNoIndexedContentError: Nothing is published in the selected connections the
            caller may read.
        HarborUnavailableError: The catalog is not configured.
    """
    level = projects[0] if len(projects) == 1 else None
    if not connections and not projects:
        return RetrievalScope(access, level, dict(filters))
    tenant_id = str(access.tenant_id)
    if not connections:
        selected = await _project_connections(catalog, tenant_id=tenant_id, projects=projects)
    else:
        selected = await _named_connections(catalog, tenant_id=tenant_id, connections=connections)
        access = _narrowed_to_sources(access, selected)
        _require_inside(projects, connections=connections)
    selected = _readable(access, selected)
    scopes = sorted({scope for connection in selected for scope in connection.source_scope_ids})
    if not scopes or not any(connection.published for connection in selected):
        where = ", ".join(projects) or ", ".join(connections)
        raise HarborNoIndexedContentError(f"Nothing is indexed yet in {where}")
    narrowed = _narrow(scopes, filters.get(SOURCE_SCOPE_FILTER))
    return RetrievalScope(access, level, {**filters, SOURCE_SCOPE_FILTER: narrowed})


def _catalog(catalog: ConnectionCatalog | None) -> ConnectionCatalog:
    if catalog is None:
        raise HarborUnavailableError("the connection catalog is not configured")
    return catalog


async def _project_connections(
    catalog: ConnectionCatalog | None, *, tenant_id: str, projects: Sequence[str]
) -> list[ConnectionSources]:
    """Return every connection of ``projects``."""
    known = _catalog(catalog)
    return [
        connection
        for project_id in projects
        for connection in await known.project_connections(tenant_id, project_id)
    ]


async def _named_connections(
    catalog: ConnectionCatalog | None, *, tenant_id: str, connections: Sequence[str]
) -> list[ConnectionSources]:
    """Return the named connections once each, or the one not-found for a ref none matches."""
    known_catalog = _catalog(catalog)
    known: dict[str, ConnectionSources] = {}
    for project_id in dict.fromkeys(ref.partition("/")[0] for ref in connections):
        for connection in await known_catalog.project_connections(tenant_id, project_id):
            known[connection.ref] = connection
    if any(ref not in known for ref in connections):
        raise HarborNotFoundError(NOT_FOUND_MESSAGE)
    return [known[ref] for ref in dict.fromkeys(connections)]


def _narrowed_to_sources(
    access: AccessContext, selected: Sequence[ConnectionSources]
) -> AccessContext:
    """Return ``access`` narrowed to the sources of ``selected``; one not-found if any is outside.

    This is an access check of its own, so it notes its refusal on the request's decision.
    """
    tenant = access.tenant_id
    scope = access.scope or AccessScope.nothing(tenant)
    located = LocatedResources(
        projects={},
        sources={
            connection.source_id: ResourceRef(tenant, connection.project_id, connection.source_id)
            for connection in selected
        },
    )
    sources = frozenset(connection.source_id for connection in selected)
    try:
        narrowed = narrow(scope, Narrowing(source_ids=sources), located)
    except HarborNotFoundError as error:
        note_check_refusal(error)
        raise
    return access.model_copy(update={"scope": narrowed})


def _readable(
    access: AccessContext, selected: Sequence[ConnectionSources]
) -> list[ConnectionSources]:
    """Keep the connections whose source ``access`` covers, so nothing else is reported on."""
    scope = access.scope or AccessScope.nothing(access.tenant_id)
    return [
        connection
        for connection in selected
        if in_scope(
            scope,
            SourceLabels(
                str(access.tenant_id), str(connection.project_id), str(connection.source_id)
            ),
        )
    ]


def _require_inside(projects: Sequence[str], *, connections: Sequence[str]) -> None:
    """Refuse a connection outside the scope's projects, when the scope names any."""
    outside = [ref for ref in connections if projects and ref.partition("/")[0] not in projects]
    if outside:
        raise ConnectionOutOfScopeError(
            f"connections fall outside the scope's projects: {', '.join(outside)}",
            {"field": "connections"},
        )


def _narrow(scopes: list[str], requested: object) -> list[str]:
    if requested is None:
        return scopes
    wanted = {requested} if isinstance(requested, str) else set(requested)  # type: ignore[call-overload]
    narrowed = [scope for scope in scopes if scope in wanted]
    if not narrowed:
        raise ConnectionOutOfScopeError(
            "source_scope_id falls outside the scope's connections", {"field": "filters"}
        )
    return narrowed
