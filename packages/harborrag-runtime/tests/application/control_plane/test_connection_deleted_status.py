"""Connection deletes keep a hidden ``deleted`` row without purge and drop it with purge."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborImmutableFieldError, HarborNotFoundError
from harborrag_core.domain.project import Project
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_runtime.application.control_plane.connection_models import (
    ConnectionKey,
    ConnectionWrite,
)
from harborrag_runtime.testing.connection_fakes import (
    JIRA_WRITE,
    ConnectionWorld,
    connection_world,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

KEY = ConnectionKey(tenant_id=TENANT_A, project_id="demo", connection_id="demo-tickets")
CONFLUENCE_WRITE = ConnectionWrite(
    "confluence", JIRA_WRITE.credentials, {"space_key": "ENG"}, name="DEMO wiki"
)


@pytest.fixture
def world() -> ConnectionWorld:
    """Return a connection world with project ``demo`` of the canary tenant TENANT_A."""
    return connection_world(
        [Project(id="demo", name="DEMO", collection="demo", tenant_id=TENANT_A)]
    )


async def test_delete_without_purge_keeps_source_row_as_deleted(world: ConnectionWorld) -> None:
    """A delete without purge keeps the row as ``deleted`` and the documents' history.

    Kills the mutant that still deletes the row without purge. From migration 0054 the
    documents labelled with the source refuse that delete, which would fail the job.
    """
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    stored = await world.service.stored(KEY)

    job_id = await world.service.delete(KEY, actor="u")
    await world.service.aclose()

    job = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    kept, _ = await world.control_plane.connections.list(tenant_ids=None, status="deleted")
    assert job is not None and job.status == "succeeded"
    assert world.removal.calls == [
        {"tenant_id": TENANT_A, "source_key": stored.source_key, "purge": False}
    ]
    assert [(row.id, row.status, row.status_detail) for row in kept] == [
        (stored.id, "deleted", {"job_id": job_id})
    ]
    with pytest.raises(HarborNotFoundError):
        await world.service.get(KEY)


async def test_delete_with_purge_removes_row_and_documents(world: ConnectionWorld) -> None:
    """A delete with purge drops the documents' history and then the row itself."""
    await world.service.put(KEY, JIRA_WRITE, actor="u")

    job_id = await world.service.delete(KEY, actor="u", purge=True)
    await world.service.aclose()

    job = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    kept, _ = await world.control_plane.connections.list(tenant_ids=None, status="deleted")
    assert job is not None and job.status == "succeeded"
    assert [call["purge"] for call in world.removal.calls] == [True]
    assert kept == []


async def test_recreating_a_deleted_connection_brings_back_its_source(
    world: ConnectionWorld,
) -> None:
    """A ``PUT`` of a deleted ``connection_id`` creates it again with the same source ID."""
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    stored = await world.service.stored(KEY)
    await world.service.delete(KEY, actor="u")
    await world.service.aclose()

    result = await world.service.put(KEY, JIRA_WRITE, actor="u_ops")

    revived = await world.service.stored(KEY)
    assert result.created is True
    assert result.connection["status"] == "active"
    assert (revived.id, revived.source_key) == (stored.id, stored.source_key)


async def test_reviving_as_another_source_type_is_refused_before_any_write(
    world: ConnectionWorld,
) -> None:
    """A ``PUT`` of a deleted ``connection_id`` with another ``source_type`` is refused.

    The service sees the hidden row, so it refuses before it validates the body or
    stores a secret, even when the new type would reject the body. Kills the mutant
    where the service's check skips the deleted row and leaves the refusal to the
    repository: validating the body for the new type then answers first.
    """
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    stored = await world.service.stored(KEY)
    await world.service.delete(KEY, actor="u")
    await world.service.aclose()
    secrets_stored = world.secrets.counter

    with pytest.raises(HarborImmutableFieldError, match="purge=true") as refused:
        await world.service.put(KEY, ConnectionWrite("confluence", {}, {}), actor="u_ops")

    assert refused.value.details == {"field": "source_type"}

    kept, _ = await world.control_plane.connections.list(tenant_ids=None, status="deleted")
    assert [(row.id, row.source_type) for row in kept] == [(stored.id, "jira")]
    assert world.secrets.counter == secrets_stored


async def test_the_refusal_of_another_source_type_names_steps_that_work(
    world: ConnectionWorld,
) -> None:
    """A deleted connection cannot be deleted again, so it must come back first.

    Kills the mutant that gives the advice for a live connection, to delete it with purge:
    that delete does not find the hidden row.
    """
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    await world.service.delete(KEY, actor="u")
    await world.service.aclose()

    with pytest.raises(HarborImmutableFieldError, match="again with its old source_type"):
        await world.service.put(KEY, CONFLUENCE_WRITE, actor="u")
    with pytest.raises(HarborNotFoundError):
        await world.service.delete(KEY, actor="u", purge=True)
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    await world.service.delete(KEY, actor="u", purge=True)
    await world.service.aclose()
    result = await world.service.put(KEY, CONFLUENCE_WRITE, actor="u")

    assert result.created is True


async def test_a_refused_revival_with_a_secret_stores_no_secret(world: ConnectionWorld) -> None:
    """A refused revival that carries a secret leaves the secret store as it was.

    The body is valid for the new type, so only the service's check of the hidden row
    stops it before the secret is written. Kills the mutant that drops that check from
    the service and leaves the refusal to the repository: the secret is then stored
    first, and the repository refuses afterwards.
    """
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    await world.service.delete(KEY, actor="u")
    await world.service.aclose()
    secrets_before = (world.secrets.counter, dict(world.secrets.values))

    with pytest.raises(HarborImmutableFieldError, match="purge=true"):
        await world.service.put(KEY, CONFLUENCE_WRITE, actor="u_ops")

    assert (world.secrets.counter, world.secrets.values) == secrets_before


async def test_a_deleted_connection_does_not_block_the_same_id_in_another_project() -> None:
    """The same ``connection_id`` of another type is a new source in another project.

    Kills the mutant that drops ``project_id`` from ``_deleted_source_type``: project P2
    would then see P1's deleted row of another type and refuse the create.
    """
    world = connection_world(
        [
            Project(id="demo", name="DEMO", collection="demo", tenant_id=TENANT_A),
            Project(id="other", name="OTHER", collection="other", tenant_id=TENANT_A),
        ]
    )
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    deleted = await world.service.stored(KEY)
    await world.service.delete(KEY, actor="u")
    await world.service.aclose()
    other_key = ConnectionKey(
        tenant_id=TENANT_A, project_id="other", connection_id=KEY.connection_id
    )

    result = await world.service.put(other_key, CONFLUENCE_WRITE, actor="u_ops")

    created = await world.service.stored(other_key)
    kept, _ = await world.control_plane.connections.list(tenant_ids=None, status="deleted")
    assert result.created is True
    assert (created.source_type, created.id != deleted.id) == ("confluence", True)
    assert [(row.id, row.project_id, row.source_type) for row in kept] == [
        (deleted.id, "demo", "jira")
    ]


async def test_a_late_finisher_leaves_a_revived_connection_alone(
    world: ConnectionWorld,
) -> None:
    """A removal pass that starts after the connection was revived changes nothing.

    A second finisher, such as one resumed on another process, re-reads the row and
    runs only while it is still ``deleting``. Kills the mutant that drops that re-read:
    the late pass would remove the revived connection's schedules and data, retire its
    secrets and, with purge, drop its row.
    """
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    before_delete = await world.service.stored(KEY)
    job_id = await world.service.delete(KEY, actor="u")
    await world.service.aclose()
    await world.service.put(KEY, JIRA_WRITE, actor="u_ops")
    schedules_after_revival = list(world.schedule_removals)
    removals_after_revival = list(world.removal.calls)
    secrets_after_revival = dict(world.secrets.values)

    await world.service.finish_deletion(before_delete, job_id=job_id, purge=True)

    revived = await world.service.stored(KEY)
    assert (revived.id, revived.status) == (before_delete.id, "active")
    assert schedules_after_revival == [KEY]
    assert world.schedule_removals == schedules_after_revival
    assert world.removal.calls == removals_after_revival
    assert world.secrets.values == secrets_after_revival
