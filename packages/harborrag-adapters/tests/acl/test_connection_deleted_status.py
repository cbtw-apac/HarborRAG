"""A connection deleted without purge stays as a hidden ``deleted`` row until re-created.

The fake and the SQL repository run the same tests, so the services tested on the fake
see the rules the database keeps.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborImmutableFieldError,
    HarborPreconditionFailedError,
)
from harborrag_core.domain.connection import Connection, ConnectionBuilder
from harborrag_core.domain.project import Project
from harborrag_core.ports.control_plane import ConnectionRepositoryPort
from harborrag_core.security.canary_corpus import PROJECT_A, TENANT_A, canary_project_id
from harborrag_core.testing.control_plane_fakes import FakeConnectionRepository

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

SCOPE = frozenset({TENANT_A})
DELETE_DETAIL = {"job_id": "job_0123456789abcdef"}


def _connection(
    connection_id: str, *, source_key: str | None = None, source_type: str = "jira"
) -> Connection:
    """Build a new connection of project A, with a pinned ``source_key`` when given."""
    builder = (
        ConnectionBuilder.for_new(
            tenant_id=TENANT_A, project_id=canary_project_id(PROJECT_A), connection_id=connection_id
        )
        .source_type(source_type)
        .credentials({"base_url": "https://example.atlassian.net"})
        .config({"jql": "project = DEMO"})
        .actor("hr.user@example.com")
    )
    if source_key is not None:
        builder.source_key(source_key)
    return builder.build()


async def _delete_without_purge(
    connections: ConnectionRepositoryPort, connection: Connection
) -> None:
    """Mark the connection ``deleted``, as a removal without purge ends."""
    await connections.set_status(
        tenant_id=TENANT_A, source_key=connection.source_key, status="deleted", detail=DELETE_DETAIL
    )


@pytest_asyncio.fixture(
    params=[
        pytest.param("fake", marks=pytest.mark.unit),
        pytest.param("sql", marks=pytest.mark.contract),
    ]
)
async def connections(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[ConnectionRepositoryPort]:
    """Yield the fake, or the SQL repository on a migrated SQLite file holding project A."""
    if request.param == "fake":
        yield FakeConnectionRepository()
        return
    dsn = f"sqlite+aiosqlite:///{tmp_path / 'control.db'}"
    run_migrations(dsn)
    engine = create_control_plane_engine(dsn)
    sessions = create_session_factory(engine)
    project_id = canary_project_id(PROJECT_A)
    await SqlProjectRepository(sessions).create(
        Project(id=project_id, tenant_id=TENANT_A, name="Project A", collection=project_id)
    )
    try:
        yield SqlConnectionRepository(sessions)
    finally:
        await engine.dispose()


async def test_deleted_connection_is_hidden_from_get_list_and_source_key_lookup(
    connections: ConnectionRepositoryPort,
) -> None:
    """Every read without a status filter skips a ``deleted`` row.

    Kills the mutants that drop the ``deleted`` filter from ``get``, ``get_by_source_key``,
    ``get_by_id`` or the unfiltered ``list``.
    """
    deleted, _ = await connections.put(_connection("employees"))
    live, _ = await connections.put(_connection("recruiting"))
    await _delete_without_purge(connections, deleted)

    listed, _ = await connections.list(tenant_ids=SCOPE)
    paged, cursor = await connections.list(tenant_ids=None, limit=1)

    assert (
        await connections.get(
            tenant_id=TENANT_A, project_id=deleted.project_id, connection_id=deleted.connection_id
        )
        is None
    )
    assert (
        await connections.get_by_source_key(tenant_id=TENANT_A, source_key=deleted.source_key)
        is None
    )
    assert await connections.get_by_id(deleted.id, tenant_ids=SCOPE) is None
    assert await connections.get_by_id(deleted.id, tenant_ids=None) is None
    assert [connection.id for connection in listed] == [live.id]
    assert ([connection.id for connection in paged], cursor) == ([live.id], None)


async def test_list_with_status_deleted_still_returns_it(
    connections: ConnectionRepositoryPort,
) -> None:
    """Asking for status ``deleted`` lists the hidden row with its removal detail."""
    deleted, _ = await connections.put(_connection("employees"))
    await connections.put(_connection("recruiting"))
    await _delete_without_purge(connections, deleted)

    listed, _ = await connections.list(
        tenant_ids=SCOPE, project_id=deleted.project_id, status="deleted"
    )

    assert [(item.id, item.status, item.status_detail) for item in listed] == [
        (deleted.id, "deleted", DELETE_DETAIL)
    ]


async def test_put_over_deleted_connection_revives_same_source_id(
    connections: ConnectionRepositoryPort,
) -> None:
    """Re-creating a deleted ``connection_id`` brings back its row and ``sources.id``.

    The revived row keeps its ``id`` and ``source_key``, so documents labelled with the
    source stay valid. Its version keeps counting, so an ETag read before the delete
    never matches. Kills the mutants that treat the row as live (``create_only`` fails
    with "already exists") or insert a second row (it collides on
    ``uq_sources_connection``).
    """
    deleted, _ = await connections.put(_connection("employees"))
    await _delete_without_purge(connections, deleted)

    with pytest.raises(HarborPreconditionFailedError, match="does not exist"):
        await connections.put(_connection("employees"), expected_version=deleted.version)
    revived, outcome = await connections.put(_connection("employees"), create_only=True)

    assert outcome == "created"
    assert (revived.id, revived.source_key) == (deleted.id, deleted.source_key)
    assert (revived.status, revived.status_detail) == ("active", None)
    assert revived.version > deleted.version
    assert (
        await connections.get(
            tenant_id=TENANT_A, project_id=deleted.project_id, connection_id=deleted.connection_id
        )
        == revived
    )


async def test_reviving_with_another_source_type_is_refused(
    connections: ConnectionRepositoryPort,
) -> None:
    """A deleted connection comes back only as its own ``source_type``.

    Its documents still name the source, so the type they were ingested with stays.
    Kills the mutant that drops the revival's ``source_type`` check, whose overwrite
    turns the hidden Jira row into a Confluence one.
    """
    deleted, _ = await connections.put(_connection("employees"))
    await _delete_without_purge(connections, deleted)

    with pytest.raises(HarborImmutableFieldError, match="purge=true") as refused:
        await connections.put(_connection("employees", source_type="confluence"))

    kept, _ = await connections.list(tenant_ids=SCOPE, status="deleted")
    assert refused.value.details == {"field": "source_type"}
    assert "again with its old source_type" in str(refused.value)
    assert [(row.id, row.source_type, row.status) for row in kept] == [
        (deleted.id, "jira", "deleted")
    ]


async def test_source_key_of_deleted_connection_stays_taken(
    connections: ConnectionRepositoryPort,
) -> None:
    """A hidden row still holds its ``source_key``, so another connection cannot take it.

    Kills the fake mutant that checks ``source_key`` collisions only among live rows,
    which the SQL unique key ``uq_sources_source_key`` would contradict.
    """
    deleted, _ = await connections.put(_connection("employees", source_key="jira-main"))
    await _delete_without_purge(connections, deleted)

    with pytest.raises(HarborConflictError):
        await connections.put(_connection("recruiting", source_key="jira-main"))

    listed, _ = await connections.list(tenant_ids=SCOPE)
    assert listed == []


async def test_put_never_writes_over_a_connection_being_deleted(
    connections: ConnectionRepositoryPort,
) -> None:
    """A removal's ``deleting`` claim wins over a put that read the version before it.

    ``set_status`` does not advance the version, so only the status guard stops the
    put. Kills the mutant that drops the status condition from the swap: the put
    would bring the claimed row back to ``active`` while its removal runs.
    """
    stored, _ = await connections.put(_connection("employees"))
    claimed = await connections.set_status(
        tenant_id=TENANT_A,
        source_key=stored.source_key,
        status="deleting",
        detail=DELETE_DETAIL,
        only_from=frozenset({"active"}),
    )

    with pytest.raises(HarborPreconditionFailedError):
        await connections.put(_connection("employees"), expected_version=stored.version)

    kept = await connections.get_by_source_key(tenant_id=TENANT_A, source_key=stored.source_key)
    assert claimed
    assert kept is not None and (kept.status, kept.version) == ("deleting", stored.version)


async def test_delete_only_from_keeps_a_row_in_another_status(
    connections: ConnectionRepositoryPort,
) -> None:
    """A removal's row delete applies only to a row still ``deleting``.

    Kills the mutant that ignores ``only_from`` in ``delete``: a purge that ends after
    the connection came back would drop the live row.
    """
    stored, _ = await connections.put(_connection("employees"))
    identity = {
        "tenant_id": TENANT_A,
        "project_id": stored.project_id,
        "connection_id": stored.connection_id,
    }

    await connections.delete(**identity, only_from=frozenset({"deleting"}))
    kept = await connections.get(**identity)
    await connections.set_status(
        tenant_id=TENANT_A, source_key=stored.source_key, status="deleting", detail=DELETE_DETAIL
    )
    await connections.delete(**identity, only_from=frozenset({"deleting"}))

    assert kept is not None and kept.status == "active"
    assert await connections.get(**identity) is None
