"""Deleting a connection that is already being deleted leaves the running removal alone."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import pytest_asyncio

from harborrag_core.domain.project import Project
from harborrag_core.testing.control_plane_fakes import FakeConnectionRepository
from harborrag_runtime.application.control_plane.removal_hold import removal_job_id
from harborrag_runtime.ingestion.connections import ConnectionUnavailableError
from harborrag_runtime.testing.connection_fakes import (
    CONNECTION_KEY,
    JIRA_WRITE,
    ConnectionWorld,
    connection_world,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

OTHER_JOB = "job_other_removal"


@pytest_asyncio.fixture
async def world() -> ConnectionWorld:
    """Return a world that stores connection ``demo/demo-tickets``."""
    world = connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])
    await world.service.put(CONNECTION_KEY, JIRA_WRITE, actor="u")
    return world


async def test_a_second_delete_returns_the_running_removal_and_lets_it_finish(
    world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that retries its DELETE gets the same job, and the data is removed once.

    Kills the mutant that claims a ``deleting`` row again: the first pass then finds
    another job on the row and stops half way, and its job stays ``running`` for good.
    """
    removing, go_on = asyncio.Event(), asyncio.Event()
    recorded = world.removal.remove

    async def remove_slowly(**kwargs: Any) -> None:
        removing.set()
        await go_on.wait()
        await recorded(**kwargs)

    monkeypatch.setattr(world.removal, "remove", remove_slowly)
    first = await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    async with asyncio.timeout(5):
        await removing.wait()

    second = await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    go_on.set()
    await world.service.aclose()

    (job,) = await world.control_plane.jobs.list(tenant_ids=None)
    assert second == first == job.id
    assert job.status == "succeeded"
    assert len(world.removal.calls) == 1


@pytest.mark.parametrize("running_purge", [True, False], ids=["purge-running", "delete-running"])
async def test_a_delete_that_asks_for_another_kind_of_removal_is_refused(
    world: ConnectionWorld, running_purge: bool
) -> None:
    """A purge cannot be turned into a plain delete half way, nor the other way round.

    Kills the mutant that overwrites the running removal's ``purge``: a connection whose
    data is being purged would keep its row, or a kept one would lose its history.
    """
    stored = await world.service.stored(CONNECTION_KEY)
    assert await world.service.claim_removal(stored, job_id=OTHER_JOB, purge=running_purge)

    with pytest.raises(ConnectionUnavailableError, match="is being deleted"):
        await world.service.delete(CONNECTION_KEY, actor="u", purge=not running_purge)
    await world.service.aclose()

    row = await world.service.stored(CONNECTION_KEY)
    assert row.status_detail == {"job_id": OTHER_JOB, "purge": running_purge}
    assert await world.control_plane.jobs.list(tenant_ids=None) == []


async def test_a_delete_that_loses_the_claim_to_another_process_returns_that_removal(
    world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes delete at once; the second finds the row claimed and joins that removal.

    Kills the mutant that leaves the second one's own job ``running``: nothing would ever
    run or finish it.
    """
    claim = FakeConnectionRepository.set_status
    stored = await world.service.stored(CONNECTION_KEY)
    raced: list[str] = []

    async def claim_second(repository: FakeConnectionRepository, **change: Any) -> bool:
        if not raced:
            raced.append(OTHER_JOB)
            await claim(
                repository,
                tenant_id=stored.tenant_id,
                source_key=stored.source_key,
                status="deleting",
                detail={"job_id": OTHER_JOB, "purge": False},
            )
        return await claim(repository, **change)

    monkeypatch.setattr(FakeConnectionRepository, "set_status", claim_second)

    job_id = await world.service.delete(CONNECTION_KEY, actor="u")
    await world.service.aclose()

    assert job_id == OTHER_JOB
    assert [job.status for job in await world.control_plane.jobs.list(tenant_ids=None)] == [
        "cancelled"
    ]


async def test_recovery_that_runs_right_after_the_claim_finishes_the_job(
    world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process may find the claimed row before the request gets any further.

    Kills the mutant that saves the job after the claim: recovery removes the connection
    without a job to finish, and the request then stores one that stays ``running``.
    """
    claim = FakeConnectionRepository.set_status
    recovered: list[int] = []

    async def claim_then_recover(repository: FakeConnectionRepository, **change: Any) -> bool:
        claimed = await claim(repository, **change)
        if change["status"] == "deleting" and not recovered:
            recovered.append(0)
            recovered.append(await world.service.resume_deletions())
        return claimed

    monkeypatch.setattr(FakeConnectionRepository, "set_status", claim_then_recover)

    job_id = await world.service.delete(CONNECTION_KEY, actor="u", purge=True)
    await world.service.aclose()

    job = await world.control_plane.jobs.get(job_id, tenant_ids=None)
    assert recovered == [0, 1]
    assert job is not None and job.status == "succeeded"
    assert len(world.removal.calls) == 1


async def test_a_second_delete_runs_a_failed_removal_again_under_its_job(
    world: ConnectionWorld,
) -> None:
    """A removal that failed is retried at once, not only by the next recovery round.

    Kills the mutant that only returns the job ID of a removal nobody is running.
    """
    world.removal.fail = True
    first = await world.service.delete(CONNECTION_KEY, actor="u")
    await world.service.aclose()
    failed = await world.control_plane.jobs.get(first, tenant_ids=None)
    assert removal_job_id(await world.service.stored(CONNECTION_KEY)) == first

    second = await world.service.delete(CONNECTION_KEY, actor="u")
    await world.service.aclose()

    retried = await world.control_plane.jobs.get(first, tenant_ids=None)
    assert failed is not None and failed.status == "failed"
    assert second == first
    assert retried is not None and retried.status == "succeeded"
