"""Which worker holds a projection cleanup job, and when the job is opened again."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import update

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.reliability import (
    CLEANUP_LEASE_SECONDS,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    PROJECTION_CLEANUP_JOBS,
)
from harborrag_core.base import utc_now
from harborrag_core.ingestion import CleanupJobState, ProjectionCleanupJob

from .ingestion_control_fixtures import advance_to_verified, candidate, make_control_plane

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _claimed_job(
    control_plane: IngestionControlPlaneDatabase,
) -> tuple[ProjectionCleanupJob, str]:
    """Queue and claim the cleanup of one version; return the claim and the version ID."""
    version = candidate("content")
    await advance_to_verified(control_plane, version)
    job = await control_plane.reliability.enqueue_cleanup(
        document_id=str(version.document_id),
        document_version_id=str(version.document_version_id),
    )
    claim = await control_plane.reliability.claim_cleanup(job.cleanup_job_id)
    assert claim is not None
    return claim, str(version.document_version_id)


async def _age_claim(
    control_plane: IngestionControlPlaneDatabase, cleanup_job_id: str, *, seconds: float
) -> None:
    """Move the job's last change ``seconds`` into the past."""
    async with control_plane.reliability._client.sessions.begin() as session:
        await session.execute(
            update(PROJECTION_CLEANUP_JOBS)
            .where(PROJECTION_CLEANUP_JOBS.c.cleanup_job_id == cleanup_job_id)
            .values(updated_at=utc_now() - timedelta(seconds=seconds))
        )


async def test_a_running_job_past_its_lease_is_listed_and_claimed_again(tmp_path: Path) -> None:
    """A crashed worker's job goes to the next worker, and only to one of them.

    Mutants killed: a RUNNING job never claimable, which leaves a removal stuck until an
    operator edits the row; a listing that skips it, so no pass ever tries the claim; a
    second claim right after the first, which would run one cleanup twice.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        reliability = control_plane.reliability
        crashed, version_id = await _claimed_job(control_plane)
        job_id = crashed.cleanup_job_id
        await _age_claim(control_plane, job_id, seconds=CLEANUP_LEASE_SECONDS + 1)

        listed = await reliability.pending_cleanup_jobs(tenant_id="DEFAULT")
        first = await reliability.claim_cleanup(job_id)
        second = await reliability.claim_cleanup(job_id)

        assert [str(job.cleanup_job_id) for job in listed] == [job_id]
        assert first is not None and first.attempt_count == 2
        assert second is None
        job = await reliability.cleanup_for_version(version_id)
        assert job is not None
        assert (job.status, job.attempt_count) == (CleanupJobState.RUNNING, 2)


async def test_a_running_job_within_its_lease_stays_with_its_worker(tmp_path: Path) -> None:
    """A cleanup that is only slow keeps its job, so two workers never share one.

    Kills the mutant that takes over any RUNNING job, whatever its age.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        claim, _ = await _claimed_job(control_plane)
        job_id = claim.cleanup_job_id
        await _age_claim(control_plane, job_id, seconds=CLEANUP_LEASE_SECONDS - 60)

        assert await control_plane.reliability.pending_cleanup_jobs(tenant_id="DEFAULT") == ()
        assert await control_plane.reliability.claim_cleanup(job_id) is None


async def test_renew_cleanup_of_a_slow_worker_starts_its_lease_again(tmp_path: Path) -> None:
    """A worker that renews before each store call keeps a job that takes long.

    Kills the mutant whose renewal checks the claim but leaves its age.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        reliability = control_plane.reliability
        claim, _ = await _claimed_job(control_plane)
        await _age_claim(control_plane, claim.cleanup_job_id, seconds=CLEANUP_LEASE_SECONDS + 1)

        assert await reliability.renew_cleanup(claim)
        assert await reliability.claim_cleanup(claim.cleanup_job_id) is None
        assert await reliability.complete_cleanup(claim)


async def test_a_worker_that_lost_its_claim_changes_nothing(tmp_path: Path) -> None:
    """A stalled worker that wakes up cannot touch the job its successor holds or finished.

    Mutants killed: a renewal or an outcome matched by the job alone, which lets a late
    failure reopen a finished cleanup, or a late completion hide one that is still running;
    the attempt compared without the state, which lets a worker finish a job twice.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        reliability = control_plane.reliability
        stalled, version_id = await _claimed_job(control_plane)
        await _age_claim(control_plane, stalled.cleanup_job_id, seconds=CLEANUP_LEASE_SECONDS + 1)
        successor = await reliability.claim_cleanup(stalled.cleanup_job_id)
        assert successor is not None

        async def late_writes() -> list[bool]:
            return [
                await reliability.renew_cleanup(stalled),
                await reliability.complete_cleanup(stalled),
                await reliability.cancel_cleanup(stalled, safe_reason_code="version_active"),
                await reliability.fail_cleanup(stalled, safe_error_code="cleanup_failed"),
            ]

        while_running = await late_writes()
        running = await reliability.cleanup_for_version(version_id)
        finished = await reliability.complete_cleanup(successor)
        after_finish = await late_writes()
        completed = await reliability.cleanup_for_version(version_id)

        assert while_running == after_finish == [False] * 4
        assert running == successor
        assert finished and not await reliability.fail_cleanup(successor, safe_error_code="late")
        assert completed is not None and completed.status == CleanupJobState.COMPLETED


@pytest.mark.parametrize("state", [CleanupJobState.COMPLETED, CleanupJobState.CANCELLED])
async def test_an_old_finished_job_is_never_claimed_again(
    tmp_path: Path, state: CleanupJobState
) -> None:
    """Age makes only a RUNNING job claimable.

    Kills the mutant that reads the age alone: a finished or cancelled cleanup would run
    again an hour later.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        reliability = control_plane.reliability
        claim, _ = await _claimed_job(control_plane)
        job_id = claim.cleanup_job_id
        if state is CleanupJobState.COMPLETED:
            assert await reliability.complete_cleanup(claim)
        else:
            assert await reliability.cancel_cleanup(claim, safe_reason_code="cleanup_cancelled")
        await _age_claim(control_plane, job_id, seconds=CLEANUP_LEASE_SECONDS + 1)

        assert await reliability.pending_cleanup_jobs(tenant_id="DEFAULT") == ()
        assert await reliability.claim_cleanup(job_id) is None


async def test_queueing_a_cleanup_that_runs_leaves_it_with_its_worker(tmp_path: Path) -> None:
    """Kills the mutant that opens an unfinished job again: two workers then share it."""
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        reliability = control_plane.reliability
        claim, version_id = await _claimed_job(control_plane)

        queued = await reliability.enqueue_cleanup(
            document_id=str(claim.document_id), document_version_id=version_id
        )

        assert queued == claim
        assert await reliability.complete_cleanup(claim)


async def test_retiring_a_version_whose_cleanup_ended_opens_the_job_again(tmp_path: Path) -> None:
    """A cleanup cancelled because the version is in use runs once the version is retired.

    Mutants killed: the ended job left closed, which keeps the version's points for good;
    the opened job not reported; the old reason kept on it.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        reliability = control_plane.reliability
        claim, version_id = await _claimed_job(control_plane)
        document_id = str(claim.document_id)
        assert await reliability.cancel_cleanup(claim, safe_reason_code="version_active")
        await control_plane.publisher.publish(
            document_id=document_id, candidate_document_version_id=version_id
        )

        retired = await control_plane.publisher.retire_removed(document_id=document_id)

        assert retired.cleanup_job_created
        job = await reliability.cleanup_for_version(version_id)
        assert job is not None
        assert (job.status, job.last_error_code) == (CleanupJobState.PENDING, None)
