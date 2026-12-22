"""A connection removal pass holds the connection alone, across processes, until it ends."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from harborrag_core.base import utc_now
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_core.testing.control_plane_fakes import FakeJobRepository, FakeLeaseRepository
from harborrag_runtime.application.control_plane import removal_hold
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey
from harborrag_runtime.application.control_plane.removal_hold import RemovalHold, removal_job_id
from harborrag_runtime.testing.connection_fakes import (
    JIRA_WRITE,
    ConnectionWorld,
    connection_world,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

KEY = ConnectionKey(tenant_id=TENANT_A, project_id="demo", connection_id="demo-tickets")
JOB = "job_removal_a"
OTHER_PROCESS = "other-process"


@pytest.fixture
def world() -> ConnectionWorld:
    """Return a connection world with project ``demo`` of the canary tenant TENANT_A."""
    return connection_world(
        [Project(id="demo", name="DEMO", collection="demo", tenant_id=TENANT_A)]
    )


async def _claimed(world: ConnectionWorld) -> Connection:
    """Store the connection and mark it ``deleting`` for ``JOB`` without starting a pass."""
    await world.service.put(KEY, JIRA_WRITE, actor="u")
    assert await world.service.claim_removal(
        await world.service.stored(KEY), job_id=JOB, purge=False
    )
    return await world.service.stored(KEY)


def _lease(world: ConnectionWorld, connection: Connection) -> str:
    """Return the name of the lease a removal pass of ``connection`` holds."""
    hold = RemovalHold(
        control_plane=world.control_plane,
        tenant_id=connection.tenant_id,
        source_key=connection.source_key,
        job_id=JOB,
        holder="",
    )
    return hold.lease


def _take_over(world: ConnectionWorld, connection: Connection) -> None:
    """Give the connection's removal lease to another process, as an expired hold allows."""
    leases = world.control_plane.leases
    assert isinstance(leases, FakeLeaseRepository)
    leases.leases[_lease(world, connection)] = (OTHER_PROCESS, utc_now() + timedelta(minutes=5))


async def test_a_pass_leaves_a_connection_another_pass_holds_alone(
    world: ConnectionWorld,
) -> None:
    """A second pass, such as recovery on another process, does nothing while one holds it.

    Kills the mutant that drops the removal lease: both passes would remove the data
    and secrets, and the first to finish could release the row while the other ran on.
    """
    connection = await _claimed(world)
    _take_over(world, connection)
    secrets_before = dict(world.secrets.values)

    await world.service.finish_deletion(connection, job_id=JOB, purge=False)

    stored = await world.service.stored(KEY)
    assert stored.status == "deleting"
    assert (world.schedule_removals, world.removal.calls) == ([], [])
    assert world.secrets.values == secrets_before


async def test_a_pass_for_another_removal_leaves_the_connection_alone(
    world: ConnectionWorld,
) -> None:
    """A pass runs only while the row is ``deleting`` for its own removal's job.

    Kills the mutant that drops the job check: a project cascade would purge a
    connection that another delete holds, and retire the row for that delete.
    """
    connection = await _claimed(world)

    await world.service.finish_deletion(connection, job_id="job_removal_b", purge=True)

    stored = await world.service.stored(KEY)
    assert (stored.status, removal_job_id(stored)) == ("deleting", JOB)
    assert (world.schedule_removals, world.removal.calls) == ([], [])


async def test_a_pass_that_loses_its_hold_stops_before_the_secrets_and_the_row(
    world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass whose lease another process took during a step does no further step.

    Kills the mutant that checks the hold only when the pass starts: the pass would
    retire the secrets and release the row while the new holder still removes data.
    """
    connection = await _claimed(world)
    recorded = world.removal.remove

    async def remove_then_lose_hold(**kwargs: Any) -> None:
        await recorded(**kwargs)
        _take_over(world, connection)

    monkeypatch.setattr(world.removal, "remove", remove_then_lose_hold)
    secrets_before = dict(world.secrets.values)

    await world.service.finish_deletion(connection, job_id=JOB, purge=False)

    stored = await world.service.stored(KEY)
    assert len(world.removal.calls) == 1
    assert world.secrets.values == secrets_before
    assert stored.status == "deleting"


async def test_a_step_that_outlives_its_hold_is_cancelled(
    world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step still running when its hold is lost is cancelled, and no later step runs.

    Kills the mutant that renews the hold only between steps: a long data removal would
    go on after another process took the row over, finished it and saw it revived.
    """
    connection = await _claimed(world)
    cancelled: list[str] = []
    monkeypatch.setattr(removal_hold, "REMOVAL_LEASE_RENEW_SECONDS", 0.01)

    async def remove_until_cancelled(**_: Any) -> None:
        _take_over(world, connection)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(connection.source_key)
            raise

    monkeypatch.setattr(world.removal, "remove", remove_until_cancelled)
    secrets_before = dict(world.secrets.values)

    async with asyncio.timeout(5):
        await world.service.finish_deletion(connection, job_id=JOB, purge=False)

    stored = await world.service.stored(KEY)
    assert cancelled == [connection.source_key]
    assert world.secrets.values == secrets_before
    assert stored.status == "deleting"


async def test_a_step_has_ended_before_a_failed_renewal_lets_the_lease_go(
    world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database error on a renewal cancels the step, and the pass waits for it to stop.

    Kills the mutant that only asks the step to stop: the lease is released while the
    step still deletes, so recovery or another process removes the same data beside it.
    """
    connection = await _claimed(world)
    order: list[str] = []
    renew, release = FakeLeaseRepository.try_acquire, FakeLeaseRepository.release
    monkeypatch.setattr(removal_hold, "REMOVAL_LEASE_RENEW_SECONDS", 0.01)

    async def fail_once_removing(
        leases: FakeLeaseRepository, name: str, holder: str, *, ttl_seconds: float
    ) -> bool:
        if "removing" in order:
            raise ConnectionResetError("database went away")
        return await renew(leases, name, holder, ttl_seconds=ttl_seconds)

    async def record_release(leases: FakeLeaseRepository, name: str, holder: str) -> None:
        order.append("released")
        await release(leases, name, holder)

    async def remove_until_cancelled(**_: Any) -> None:
        order.append("removing")
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.05)
            order.append("stopped")

    monkeypatch.setattr(FakeLeaseRepository, "try_acquire", fail_once_removing)
    monkeypatch.setattr(FakeLeaseRepository, "release", record_release)
    monkeypatch.setattr(world.removal, "remove", remove_until_cancelled)

    async with asyncio.timeout(5):
        await world.service.finish_deletion(connection, job_id=JOB, purge=False)

    assert order == ["removing", "stopped", "released"]


async def test_recovery_goes_on_after_a_connection_whose_pass_breaks(
    world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error outside the removal steps, such as a job that cannot be read, is contained.

    Kills the mutant that lets it end the round: every removal behind it waits for good.
    """
    broken = await _claimed(world)
    other = ConnectionKey(tenant_id=TENANT_A, project_id="demo", connection_id="demo-wiki")
    await world.service.put(other, JIRA_WRITE, actor="u")
    assert await world.service.claim_removal(
        await world.service.stored(other), job_id="job_removal_b", purge=False
    )
    read_job = FakeJobRepository.get

    async def fail_for_one(
        jobs: FakeJobRepository, job_id: str, *, tenant_ids: frozenset[str] | None
    ) -> Job | None:
        if job_id == JOB:
            raise ConnectionResetError("database went away")
        return await read_job(jobs, job_id, tenant_ids=tenant_ids)

    monkeypatch.setattr(FakeJobRepository, "get", fail_for_one)

    assert await world.service.resume_deletions() == 2

    kept, _ = await world.control_plane.connections.list(tenant_ids=None, status="deleted")
    assert [row.connection_id for row in kept] == ["demo-wiki"]
    assert (await world.service.stored(KEY)).status == broken.status == "deleting"


async def test_a_pass_releases_its_hold_so_recovery_can_finish_a_failed_removal(
    world: ConnectionWorld,
) -> None:
    """A failed pass lets its lease go, and the next pass finishes the removal.

    Kills the mutant that keeps the lease after the pass: recovery would wait out the
    whole lease before it could retry.
    """
    connection = await _claimed(world)
    world.removal.fail = True

    await world.service.finish_deletion(connection, job_id=JOB, purge=False)
    failed = await world.service.stored(KEY)
    await world.service.finish_deletion(connection, job_id=JOB, purge=False)

    kept, _ = await world.control_plane.connections.list(tenant_ids=None, status="deleted")
    assert failed.status == "deleting"
    assert [row.id for row in kept] == [connection.id]
    assert len(world.removal.calls) == 2
