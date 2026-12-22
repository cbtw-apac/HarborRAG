"""The production connection catalog reads a project's connections and their ingestion records."""

from __future__ import annotations

import pytest

from harborrag_core.domain.connection import Connection
from harborrag_core.schemas.ids import ProjectId, SourceId
from harborrag_core.testing.control_plane_fakes import FakeConnectionRepository
from harborrag_engine.chat.scope import (
    ConnectionSources,
    ControlPlaneConnectionCatalog,
)

pytestmark = pytest.mark.unit


class _Records:
    """Source scopes and published state keyed by a connection's ``source_key``, read in batches."""

    def __init__(self) -> None:
        self.scopes = {"legacy-jira": ["scope-a", "scope-b"]}
        self.published = {"legacy-jira"}
        self.asked: list[tuple[str, tuple[str, ...]]] = []

    async def source_scope_ids_by_connection(
        self, *, tenant_id: str, connection_ids: list[str]
    ) -> dict[str, list[str]]:
        self.asked.append(("scopes", tuple(connection_ids)))
        return {key: self.scopes.get(key, []) for key in connection_ids}

    async def published_connection_ids(
        self, *, tenant_id: str, connection_ids: list[str]
    ) -> set[str]:
        self.asked.append(("published", tuple(connection_ids)))
        return self.published & set(connection_ids)


def _connection(project_id: str, connection_id: str, source_key: str, tenant: str = "ACME"):
    return Connection(
        id=f"{tenant}-{project_id}-{connection_id}",
        tenant_id=tenant,
        project_id=project_id,
        connection_id=connection_id,
        source_key=source_key,
        source_type="jira",
        name=connection_id,
    )


@pytest.mark.asyncio
async def test_a_projects_connections_are_read_by_their_source_key() -> None:
    """Each connection carries its row's ID as the source its documents are labelled with.

    Kills the mutant: the source taken from ``source_key``, which names no labelled source,
    so every connection narrowing would answer not found.
    """
    repository = FakeConnectionRepository()
    for connection in (
        _connection("demo", "tickets", "legacy-jira"),
        _connection("demo", "wiki", "demo/wiki"),
        _connection("other", "board", "other/board"),
        _connection("demo", "tickets", "globex-jira", tenant="GLOBEX"),
    ):
        repository.connections[connection.id] = connection
    records = _Records()

    async def index() -> _Records:
        return records

    catalog = ControlPlaneConnectionCatalog(lambda: repository, index)  # type: ignore[arg-type]

    found = await catalog.project_connections("ACME", "demo")

    assert found == (
        ConnectionSources(
            "demo/tickets",
            SourceId("ACME-demo-tickets"),
            ProjectId("demo"),
            ("scope-a", "scope-b"),
            published=True,
        ),
        ConnectionSources(
            "demo/wiki", SourceId("ACME-demo-wiki"), ProjectId("demo"), (), published=False
        ),
    )
    assert records.asked == [
        ("scopes", ("legacy-jira", "demo/wiki")),
        ("published", ("legacy-jira", "demo/wiki")),
    ]
