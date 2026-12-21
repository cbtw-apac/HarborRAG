"""Purging a connection that an access grant names is refused before any job starts."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError, HarborInUseError
from harborrag_core.domain.project import Project
from harborrag_core.schemas.ids import GrantId, ProjectId, SourceId, TenantId, new_grant_id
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
    """A purge of an ungranted connection asks about its own source and runs.

    Kills the mutant that refuses every purge once a grants lookup is wired.
    """
    world, stub, _ = await _granted_world(named=False)
    stored = await world.service.stored(CONNECTION_KEY)

    job_id = await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    await world.service.aclose()

    job = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    assert job is not None and job.status == "succeeded"
    assert set(stub.calls) == {("demo", stored.id)}


class _LateGrant(GrantsNamingStub):
    """Names its grants only once it was asked ``hidden_for`` times, as if added meanwhile."""

    hidden_for: int = 0

    async def __call__(
        self, tenant_id: TenantId, *, project_id: ProjectId, source_id: SourceId | None = None
    ) -> tuple[GrantId, ...]:
        """Answer none for the first ``hidden_for`` questions."""
        named = await super().__call__(tenant_id, project_id=project_id, source_id=source_id)
        return named if len(self.calls) > self.hidden_for else ()


async def _late_world(*, hidden_for: int) -> tuple[ConnectionWorld, _LateGrant]:
    """Return a world whose connection gets a grant after ``hidden_for`` checks."""
    stub = _LateGrant()
    stub.hidden_for = hidden_for
    world = connection_world(
        [Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")],
        grants_naming=stub,
    )
    await world.service.put(CONNECTION_KEY, JIRA_WRITE, actor="u")
    stored = await world.service.stored(CONNECTION_KEY)
    stub.named[("demo", stored.id)] = (new_grant_id(),)
    return world, stub


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_grant_added_before_the_claim_refuses_the_purge_and_frees_the_connection() -> None:
    """The check runs again once the row is claimed, and the claim is then given back.

    Kills the mutants: no second check, so the purge starts; the claim kept, so the caller
    is refused but the connection stays ``deleting``; and the job left ``running``.
    """
    world, _ = await _late_world(hidden_for=1)

    with pytest.raises(HarborInUseError):
        await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    await world.service.aclose()

    stored = await world.service.stored(CONNECTION_KEY)
    assert (stored.status, stored.status_detail) == ("active", None)
    assert [job.status for job in await world.control_plane.jobs.list(tenant_ids=None)] == [
        "failed"
    ]
    assert (world.schedule_removals, world.removal.calls) == ([], [])


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_grant_found_by_the_pass_stops_it_before_anything_is_removed() -> None:
    """The job says which grant to revoke, and recovery finishes once it is gone.

    Kills the mutant that checks only in the request: the data, history and secrets go,
    then the row's delete fails on the grant's key, again in every recovery round.
    """
    world, stub = await _late_world(hidden_for=2)

    job_id = await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    await world.service.aclose()
    blocked = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    touched = [*world.schedule_removals, *world.removal.calls]
    stub.named.clear()
    await world.service.resume_deletions()

    finished = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    assert blocked is not None and blocked.status == "failed"
    assert blocked.last_error is not None
    assert "access grant still names this connection's source" in blocked.last_error
    assert touched == []
    assert finished is not None and finished.status == "succeeded"
    assert len(world.removal.calls) == 1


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
