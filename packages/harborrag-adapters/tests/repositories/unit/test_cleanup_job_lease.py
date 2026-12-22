"""A projection cleanup job whose worker stopped can be claimed again."""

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
from harborrag_core.ingestion import CleanupJobState

from .ingestion_control_fixtures import advance_to_verified, candidate, make_control_plane

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _claimed_job(control_plane: IngestionControlPlaneDatabase) -> tuple[str, str]:
    """Queue and claim the cleanup of one version; return its job and version IDs."""
    version = candidate("content")
    await advance_to_verified(control_plane, version)
    job = await control_plane.reliability.enqueue_cleanup(
        document_id=str(version.document_id),
        document_version_id=str(version.document_version_id),
    )
    assert await control_plane.reliability.claim_cleanup(str(job.cleanup_job_id))
    return str(job.cleanup_job_id), str(version.document_version_id)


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
        job_id, version_id = await _claimed_job(control_plane)
        await _age_claim(control_plane, job_id, seconds=CLEANUP_LEASE_SECONDS + 1)

        listed = await reliability.pending_cleanup_jobs(tenant_id="DEFAULT")
        first = await reliability.claim_cleanup(job_id)
        second = await reliability.claim_cleanup(job_id)

        assert [str(job.cleanup_job_id) for job in listed] == [job_id]
        assert (first, second) == (True, False)
        job = await reliability.cleanup_for_version(version_id)
        assert job is not None
        assert (job.status, job.attempt_count) == (CleanupJobState.RUNNING, 2)


async def test_a_running_job_within_its_lease_stays_with_its_worker(tmp_path: Path) -> None:
    """A cleanup that is only slow keeps its job, so two workers never share one.

    Kills the mutant that takes over any RUNNING job, whatever its age.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        job_id, _ = await _claimed_job(control_plane)
        await _age_claim(control_plane, job_id, seconds=CLEANUP_LEASE_SECONDS - 60)

        assert await control_plane.reliability.pending_cleanup_jobs(tenant_id="DEFAULT") == ()
        assert not await control_plane.reliability.claim_cleanup(job_id)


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
        job_id, _ = await _claimed_job(control_plane)
        if state is CleanupJobState.COMPLETED:
            await reliability.complete_cleanup(job_id)
        else:
            await reliability.cancel_cleanup(job_id, safe_reason_code="cleanup_cancelled")
        await _age_claim(control_plane, job_id, seconds=CLEANUP_LEASE_SECONDS + 1)

        assert await reliability.pending_cleanup_jobs(tenant_id="DEFAULT") == ()
        assert not await reliability.claim_cleanup(job_id)
