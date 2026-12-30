"""Build connections and their resolved snapshots for runtime tests."""

from __future__ import annotations

from typing import Any

from harborrag_core.domain.connection import Connection, ConnectionBuilder
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.domain.project import Project
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.control_plane import ConnectionRepositoryPort, ProjectRepositoryPort
from harborrag_core.testing.control_plane_fakes import FakeProjectRepository
from harborrag_runtime.config.connectors.models import source_types
from harborrag_runtime.ingestion.connections import ResolvedConnection, SourceLabelResolver

DEFAULT_SOURCE_ID = "src_0000000000000000000000000000d0c5"


def resolved_connection(  # noqa: PLR0913 - one keyword per connection part
    source_type: str,
    *,
    tenant_id: str = "tenant-1",
    source_key: str = "docs",
    credentials: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    tuning: dict[str, Any] | None = None,
    labels: SourceLabels | None = None,
) -> ResolvedConnection:
    """Validate the parts against the source type and return the run's view of them.

    Without ``labels`` the connection is labelled with ``tenant_id``, the ``default``
    project and ``DEFAULT_SOURCE_ID``.
    """
    spec = source_types.get(source_type)
    validated = spec.validate(credentials or {}, config or {}, tuning)
    snapshot = ConnectionSnapshot(
        tenant_id=tenant_id,
        source_key=source_key,
        source_type=spec.source_type,
        credentials=validated.credentials,
        config=validated.config,
        tuning=validated.tuning,
    )
    return ResolvedConnection(
        snapshot=snapshot,
        spec=spec,
        labels=labels or SourceLabels(tenant_id, "default", DEFAULT_SOURCE_ID),
    )


def connection_row(  # noqa: PLR0913 - one keyword per connection part
    source_type: str,
    *,
    tenant_id: str = "tenant-1",
    project_id: str = "default",
    connection_id: str = "docs",
    source_key: str | None = None,
    credentials: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    tuning: dict[str, Any] | None = None,
) -> Connection:
    """Return a stored connection row as the API or the YAML import writes it."""
    return (
        ConnectionBuilder.for_new(
            tenant_id=tenant_id, project_id=project_id, connection_id=connection_id
        )
        .source_type(source_types.get(source_type).source_type)
        .source_key(source_key or connection_id)
        .credentials(credentials or {})
        .config(config or {})
        .tuning(tuning or {})
        .build()
    )


def project_row(*, tenant_id: str = "tenant-1", project_id: str = "default") -> Project:
    """Return a stored project row; the defaults are the project ``connection_row`` uses."""
    return Project(id=project_id, name=project_id, collection=project_id, tenant_id=tenant_id)


def label_resolver(
    connections: ConnectionRepositoryPort, projects: ProjectRepositoryPort | None = None
) -> SourceLabelResolver:
    """Return a label resolver over ``connections`` and ``projects``.

    Without ``projects`` it reads a store that holds only ``project_row()``.
    """
    if projects is None:
        default = project_row()
        projects = FakeProjectRepository({default.id: default})
    return SourceLabelResolver(connections, projects)


class CountingLabelResolver(SourceLabelResolver):
    """The real label resolver, counting how often a connection's labels are looked up.

    Args:
        connections: Stored connections, looked up by source key.
        projects: Stored projects.
    """

    def __init__(
        self, connections: ConnectionRepositoryPort, projects: ProjectRepositoryPort
    ) -> None:
        super().__init__(connections, projects)
        self.lookups = 0

    async def resolve(self, *, tenant_id: str, source_key: str) -> SourceLabels:
        """Count the lookup, then resolve it as the real resolver does."""
        self.lookups += 1
        return await super().resolve(tenant_id=tenant_id, source_key=source_key)
