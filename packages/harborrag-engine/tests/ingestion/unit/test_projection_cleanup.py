"""A projection cleanup ends its own job, and leaves a job it lost to the next worker."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast

import pytest

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.ingestion import CleanupJobState, ProjectionCleanupJob
from harborrag_core.ports import KnowledgeGraphRepositoryPort
from harborrag_core.ports.document_release import DocumentControlPort
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
from harborrag_engine.ingestion import VectorProjectionStore
from harborrag_engine.ingestion.maintenance.cleanup import (
    ProjectionCleanupBatch,
    ProjectionCleanupService,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _pass(*_: object, **__: object) -> None:
    """Do nothing, as a store call that succeeds."""


@dataclass
class _Reliability:
    """One cleanup job, which only the holder of its latest claim can change.

    Attributes:
        job: The stored job.
        before_fail: Runs before a failure is stored, for example to refuse the write.
    """

    job: ProjectionCleanupJob = field(
        default_factory=lambda: ProjectionCleanupJob(
            cleanup_job_id="job-1",
            document_id=DocumentId("document-1"),
            document_version_id=DocumentVersionId("version-1"),
            status=CleanupJobState.PENDING,
            attempt_count=0,
        )
    )
    before_fail: Callable[[], Awaitable[None]] = _pass

    def take_over(self) -> None:
        """Claim the job for another worker, as after a lapsed lease."""
        self.job = self.job.model_copy(
            update={
                "status": CleanupJobState.RUNNING,
                "attempt_count": self.job.attempt_count + 1,
            }
        )

    async def pending_cleanup_jobs(self, **_: object) -> tuple[ProjectionCleanupJob, ...]:
        """Return the job."""
        return (self.job,)

    async def claim_cleanup(self, cleanup_job_id: str) -> ProjectionCleanupJob | None:
        """Claim the job for this worker."""
        assert cleanup_job_id == self.job.cleanup_job_id
        self.take_over()
        return self.job

    async def renew_cleanup(self, claim: ProjectionCleanupJob) -> bool:
        """Whether ``claim`` still holds the job."""
        return claim == self.job

    async def complete_cleanup(self, claim: ProjectionCleanupJob) -> bool:
        """Complete the job for its holder."""
        return self._end(claim, CleanupJobState.COMPLETED)

    async def cancel_cleanup(self, claim: ProjectionCleanupJob, *, safe_reason_code: str) -> bool:
        """Cancel the job for its holder."""
        return self._end(claim, CleanupJobState.CANCELLED, safe_reason_code)

    async def fail_cleanup(self, claim: ProjectionCleanupJob, *, safe_error_code: str) -> bool:
        """Fail the job for its holder."""
        await self.before_fail()
        return self._end(claim, CleanupJobState.FAILED, safe_error_code)

    async def projection_manifest(self, _document_version_id: str) -> object:
        """Return a manifest, so the version has points to delete."""
        return SimpleNamespace()

    def _end(
        self, claim: ProjectionCleanupJob, status: CleanupJobState, code: str | None = None
    ) -> bool:
        if claim != self.job:
            return False
        self.job = self.job.model_copy(update={"status": status, "last_error_code": code})
        return True


@dataclass
class _World:
    """A cleanup over one job and two stores.

    Attributes:
        reliability: Holds the job.
        delete_points: What the vector store does when asked to delete.
        delete_graph: What the graph store does when asked to delete.
        active: Whether the document publishes the version again.
        deleted: The stores whose delete was called.
    """

    reliability: _Reliability = field(default_factory=_Reliability)
    delete_points: Callable[..., Awaitable[None]] = _pass
    delete_graph: Callable[..., Awaitable[None]] = _pass
    active: bool = False
    deleted: list[str] = field(default_factory=list)

    async def clean(self) -> ProjectionCleanupBatch:
        """Run one pass over the job."""

        async def active_versions(_document_ids: object) -> dict[str, object]:
            version = SimpleNamespace(document_version_id="version-1")
            return {"document-1": version} if self.active else {}

        async def delete_manifest(*args: object, **kwargs: object) -> None:
            self.deleted.append("points")
            await self.delete_points(*args, **kwargs)

        async def delete_version(*args: object, **kwargs: object) -> None:
            self.deleted.append("graph")
            await self.delete_graph(*args, **kwargs)

        control = SimpleNamespace(
            reliability=self.reliability,
            document_versions=SimpleNamespace(active_versions=active_versions),
        )
        service = ProjectionCleanupService(
            control=cast("DocumentControlPort", control),
            vector_store=cast(
                "VectorProjectionStore", SimpleNamespace(delete_manifest=delete_manifest)
            ),
            graph_store=cast(
                "KnowledgeGraphRepositoryPort", SimpleNamespace(delete_version=delete_version)
            ),
        )
        return await service.run_pending(tenant_id="acme")


async def test_run_pending_with_a_claimed_job_deletes_both_projections() -> None:
    """A worker that keeps its claim deletes the points and the graph, then completes.

    Kills the mutant that takes its own claim for a lost one.
    """
    world = _World()

    batch = await world.clean()

    assert batch == ProjectionCleanupBatch(claimed=1, completed=1, cancelled=0, failed=0)
    assert world.deleted == ["points", "graph"]
    assert world.reliability.job.status == CleanupJobState.COMPLETED


async def test_run_pending_with_a_claim_lost_before_the_deletes_deletes_nothing() -> None:
    """A worker that stalled after its claim leaves the version to the worker that took over.

    Mutants killed: no check before the first delete, which removes the points of a version
    that was cleaned and indexed again in the meantime; the lost job counted as failed,
    which would make a removal report an error the job never had.
    """
    world = _World()

    async def stall(_document_version_id: str) -> object:
        world.reliability.take_over()
        return SimpleNamespace()

    world.reliability.projection_manifest = stall  # type: ignore[method-assign]

    batch = await world.clean()

    assert batch == ProjectionCleanupBatch(claimed=1, completed=0, cancelled=0, failed=0)
    assert world.deleted == []
    assert (world.reliability.job.status, world.reliability.job.attempt_count) == (
        CleanupJobState.RUNNING,
        2,
    )


async def test_run_pending_with_a_claim_lost_between_the_deletes_keeps_the_graph() -> None:
    """The claim is checked before each delete, not once for both.

    Kills the mutant that renews the claim only before the points are deleted.
    """
    world = _World()

    async def stall(*_: object, **__: object) -> None:
        world.reliability.take_over()

    world.delete_points = stall

    batch = await world.clean()

    assert (batch.completed, batch.failed) == (0, 0)
    assert world.deleted == ["points"]
    assert world.reliability.job.status == CleanupJobState.RUNNING


@pytest.mark.parametrize("ending", ["completed", "cancelled", "failed"])
async def test_run_pending_with_a_claim_lost_at_the_end_reports_no_outcome(ending: str) -> None:
    """An outcome the job did not take is not counted either.

    Kills the mutants that ignore what completing, cancelling or failing the job returned.
    """
    world = _World(active=ending == "cancelled")

    async def finish_elsewhere(*_: object, **__: object) -> None:
        world.reliability.take_over()
        if ending == "failed":
            raise ConnectionResetError("graph went away")

    if ending == "cancelled":
        cancel = world.reliability.cancel_cleanup

        async def cancel_late(claim: ProjectionCleanupJob, *, safe_reason_code: str) -> bool:
            world.reliability.take_over()
            return await cancel(claim, safe_reason_code=safe_reason_code)

        world.reliability.cancel_cleanup = cancel_late  # type: ignore[method-assign]
    world.delete_graph = finish_elsewhere

    batch = await world.clean()

    assert batch == ProjectionCleanupBatch(claimed=1, completed=0, cancelled=0, failed=0)
    assert world.reliability.job.status == CleanupJobState.RUNNING


async def test_run_pending_when_cancelled_gives_the_job_back_and_stops() -> None:
    """A cancelled cleanup is failed at once, and the cancellation reaches the caller.

    Mutants killed: the job left running with no worker; the cancellation swallowed.
    """
    world = _World()

    async def cancel(*_: object, **__: object) -> None:
        raise asyncio.CancelledError

    world.delete_graph = cancel

    with pytest.raises(asyncio.CancelledError):
        await world.clean()

    assert world.reliability.job.status == CleanupJobState.FAILED
    assert world.reliability.job.last_error_code == "projection_cleanup_interrupted"


async def test_run_pending_when_cancelled_twice_still_gives_the_job_back() -> None:
    """A second cancellation does not stop the write that gives the job back.

    Kills the mutant that awaits the write without a shield.
    """
    world = _World()
    deleting, writing, written = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hang(*_: object, **__: object) -> None:
        deleting.set()
        await asyncio.Event().wait()

    async def write_slowly() -> None:
        writing.set()
        await written.wait()

    world.delete_graph = hang
    world.reliability.before_fail = write_slowly
    cleaning = asyncio.create_task(world.clean())
    async with asyncio.timeout(10):
        await deleting.wait()
        cleaning.cancel()
        await writing.wait()
        cleaning.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleaning
        written.set()
        while world.reliability.job.status != CleanupJobState.FAILED:
            await asyncio.sleep(0)

    assert world.reliability.job.last_error_code == "projection_cleanup_interrupted"


async def test_run_pending_when_the_job_cannot_be_given_back_logs_it_and_stops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A database error while the job is given back does not replace the cancellation.

    Mutants killed: the error let out, which the caller would record as a failed removal;
    the error dropped without a log line; the line without a traceback.
    """
    world = _World()

    async def cancel(*_: object, **__: object) -> None:
        raise asyncio.CancelledError

    async def refuse() -> None:
        raise ConnectionResetError("database went away")

    world.delete_graph = cancel
    world.reliability.before_fail = refuse

    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        await world.clean()

    assert "could not be given back" in caplog.text
    assert "ConnectionResetError" in caplog.text
    assert "database went away" in caplog.text


@pytest.mark.parametrize(
    ("cause", "has_traceback"),
    [
        pytest.param(HarborUnavailableError("graph store down"), False, id="store-down"),
        pytest.param(KeyError("a bug"), True, id="unexpected"),
    ],
)
async def test_run_pending_when_a_delete_fails_logs_where_an_unexpected_error_came_from(
    caplog: pytest.LogCaptureFixture, cause: Exception, has_traceback: bool
) -> None:
    """An unreachable store needs no traceback; any other error is a bug to locate.

    Kills the mutants that log every cause alike, with a traceback or without one.
    """
    world = _World()

    async def refuse(*_: object, **__: object) -> None:
        raise cause

    world.delete_graph = refuse

    with caplog.at_level(logging.ERROR):
        await world.clean()

    (record,) = caplog.records
    assert "Projection cleanup failed" in record.getMessage()
    assert bool(record.exc_info) is has_traceback
