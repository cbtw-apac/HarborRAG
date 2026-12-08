"""Purging a connection that an access grant names is refused before any job starts."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError, HarborInUseError
from harborrag_core.domain.project import Project
from harborrag_core.schemas.ids import GrantId, new_grant_id
from harborrag_runtime.testing.connection_fakes import (
    CONNECTION_KEY,
    JIRA_WRITE,
    ConnectionWorld,
    GrantsNamingStub,
    connection_world,
)

pytestmark = pytest.mark.unit


async def _granted_world(*, named: bool) -> tuple[ConnectionWorld, GrantsNamingStub, list[GrantId]]:
    """Return a world with connection ``demo/demo-tickets`` and a stub naming grants on it."""
    stub = GrantsNamingStub()
    world = connection_world(
        [Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")],
        grants_naming=stub,
    )
    await world.service.put(CONNECTION_KEY, JIRA_WRITE, actor="u")
    stored = await world.service.stored(CONNECTION_KEY)
    grants = sorted([new_grant_id(), new_grant_id()])
    if named:
        stub.named[("demo", stored.id)] = tuple(grants)
    return world, stub, grants


@pytest.mark.acl
@pytest.mark.asyncio
async def test_purging_a_granted_connection_is_refused_up_front_naming_grants() -> None:
    """A purge of a connection a grant names is refused before any job or status change.

    Kills the mutant with no guard: the job starts and later fails on the grant's
    RESTRICT foreign key, leaving a connection stuck ``deleting``.
    """
    world, stub, grants = await _granted_world(named=True)
    stored = await world.service.stored(CONNECTION_KEY)

    with pytest.raises(HarborInUseError) as refused:
        await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    await world.service.aclose()

    assert refused.value.details == {"grant_ids": grants}
    assert stub.calls == [("demo", stored.id)]
    assert await world.control_plane.jobs.list(tenant_ids=None) == []
    assert world.removal.calls == []
    assert (await world.service.stored(CONNECTION_KEY)).status == "active"


@pytest.mark.acl
@pytest.mark.asyncio
async def test_delete_without_purge_of_granted_connection_still_succeeds() -> None:
    """A delete without purge keeps the source row, so the grant stays valid and nothing asks.

    Kills the mutant that refuses every delete of a granted connection, which would stop
    operators from taking a connection offline.
    """
    world, stub, _ = await _granted_world(named=True)

    job_id = await world.service.delete(CONNECTION_KEY, actor="u")
    await world.service.aclose()

    job = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    assert job is not None and job.status == "succeeded"
    assert stub.calls == []


@pytest.mark.acl
@pytest.mark.asyncio
async def test_purging_a_connection_no_grant_names_still_starts_its_job() -> None:
    """A purge of an ungranted connection asks the store once and runs.

    Kills the mutant that refuses every purge once a grants lookup is wired.
    """
    world, stub, _ = await _granted_world(named=False)

    job_id = await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    await world.service.aclose()

    job = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    assert job is not None and job.status == "succeeded"
    assert len(stub.calls) == 1


@pytest.mark.acl
@pytest.mark.asyncio
async def test_purge_when_the_grants_cannot_be_read_is_refused_and_starts_nothing() -> None:
    """An unreadable grants store refuses the purge instead of guessing there are none.

    Kills the mutant that treats a failed lookup as no grants and starts the job.
    """
    world, stub, _ = await _granted_world(named=False)
    stub.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    await world.service.aclose()

    assert await world.control_plane.jobs.list(tenant_ids=None) == []
    assert world.removal.calls == []
    assert (await world.service.stored(CONNECTION_KEY)).status == "active"
