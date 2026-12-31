"""A save never sets a finished job back to queued or running, in memory or over SQL.

A background pass reads its job first and saves it later, so its copy can be older than the
row. Every backend runs the same cases.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from harborrag_adapters.repositories.database.control_plane.jobs import SqlJobRepository
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_core.base import utc_now
from harborrag_core.domain.job import Job, JobStatus
from harborrag_core.ports.control_plane import JobRepositoryPort
from harborrag_core.testing.control_plane_fakes import FakeJobRepository

pytestmark = [pytest.mark.contract, pytest.mark.asyncio]

RUNNING = Job(
    id="job_demo",
    source_id="demo",
    project_id="demo",
    job_type="delete_project",
    tenant_id="acme",
    status="running",
)


@pytest.fixture(params=["memory", "sql"])
def jobs(request: pytest.FixtureRequest, sessions: SessionFactory) -> JobRepositoryPort:
    """Return an empty job repository of the backend under test."""
    return FakeJobRepository() if request.param == "memory" else SqlJobRepository(sessions)


@pytest.mark.parametrize(
    ("finished", "late"),
    [("succeeded", "running"), ("failed", "queued"), ("cancelled", "running")],
)
async def test_a_late_save_changes_nothing_of_a_finished_job(
    jobs: JobRepositoryPort, finished: JobStatus, late: JobStatus
) -> None:
    """The stored job keeps its status, end time and error, and is what the save returns.

    Kills the mutants: the late copy written over the row; and only some of its fields kept
    out, such as the error of a pass that no longer matters.
    """
    await jobs.save(RUNNING)
    ended = await jobs.save(
        replace(RUNNING, status=finished, finished_at=utc_now(), last_error="the reason")
    )

    answered = await jobs.save(replace(RUNNING, status=late, last_error="connections remain"))

    stored = await jobs.get(RUNNING.id, tenant_ids=None)
    assert stored == ended
    assert answered == ended


async def test_a_finished_job_can_end_differently(jobs: JobRepositoryPort) -> None:
    """A connection removal that failed is run again, and its job then succeeds.

    Kills the mutant that refuses every save of a finished job.
    """
    await jobs.save(replace(RUNNING, status="failed", finished_at=utc_now(), last_error="x"))

    await jobs.save(replace(RUNNING, status="succeeded", finished_at=utc_now()))

    stored = await jobs.get(RUNNING.id, tenant_ids=None)
    assert stored is not None
    assert (stored.status, stored.last_error) == ("succeeded", None)
