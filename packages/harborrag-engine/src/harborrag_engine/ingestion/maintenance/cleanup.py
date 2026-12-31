"""Cleanup of rebuildable document projections.

Deletes version-addressed vector and graph projections for jobs queued in the
document control plane. Never touches canonical evidence, and a job for the
active version is cancelled rather than run.

A worker renews its claim before each delete and stops once another worker has taken the
job over. The stores do not check the claim: a worker suspended for a whole lease between a
renewal and the delete after it can still delete late.

Entry point: ProjectionCleanupService.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.ingestion import CleanupPolicy, ProjectionCleanupJob
from harborrag_core.ports import KnowledgeGraphRepositoryPort
from harborrag_core.ports.document_release import DocumentControlPort
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import VectorProjectionStore

logger = logging.getLogger("harborrag.engine.ingestion.maintenance.cleanup")


class _ClaimLostError(Exception):
    """Another worker has taken the cleanup job over."""


@dataclass(frozen=True, slots=True)
class ProjectionCleanupBatch:
    """Counts of one cleanup pass.

    Attributes:
        claimed: Jobs this pass claimed, with any that another worker then took over.
        completed: Claimed jobs whose projections were deleted.
        cancelled: Claimed jobs skipped because the version is active.
        failed: Claimed jobs that raised and were marked failed.
    """

    claimed: int
    completed: int
    cancelled: int
    failed: int


class ProjectionCleanupService:
    """Delete version-addressed projections without touching canonical evidence.

    Args:
        control: Document control plane holding cleanup jobs and active versions.
        vector_store: Store the vector projections are deleted from.
        graph_store: Store the graph versions are deleted from.
    """

    def __init__(
        self,
        *,
        control: DocumentControlPort,
        vector_store: VectorProjectionStore,
        graph_store: KnowledgeGraphRepositoryPort,
    ) -> None:
        self._control = control
        self._vector_store = vector_store
        self._graph_store = graph_store
        self._policy = CleanupPolicy()

    async def run_scope(
        self,
        *,
        tenant_id: str,
        source_scope_id: str,
        limit: int = 100,
    ) -> ProjectionCleanupBatch:
        """Run the pending cleanup jobs of one source scope.

        Args:
            tenant_id: Tenant that owns the jobs.
            source_scope_id: Source scope whose jobs run.
            limit: Maximum jobs claimed in this pass.

        Returns:
            Counts of what this pass did.
        """
        jobs = await self._control.reliability.pending_cleanup_jobs(
            tenant_id=tenant_id,
            limit=limit,
            source_scope_id=source_scope_id,
        )
        return await self._run(jobs, tenant_id=tenant_id)

    async def run_documents(
        self,
        *,
        tenant_id: str,
        document_ids: Sequence[str],
        limit: int = 100,
    ) -> ProjectionCleanupBatch:
        """Run the pending cleanup jobs of the given documents.

        Args:
            tenant_id: Tenant that owns the jobs.
            document_ids: Documents whose jobs run.
            limit: Maximum jobs claimed in this pass.

        Returns:
            Counts of what this pass did.
        """
        jobs = await self._control.reliability.pending_cleanup_jobs(
            tenant_id=tenant_id,
            limit=limit,
            document_ids=document_ids,
        )
        return await self._run(jobs, tenant_id=tenant_id)

    async def run_pending(
        self,
        *,
        tenant_id: str,
        limit: int = 1_000,
    ) -> ProjectionCleanupBatch:
        """Drain this tenant's jobs after a tenant-wide reindex.

        Args:
            tenant_id: Tenant that owns the jobs.
            limit: Maximum jobs claimed in this pass.

        Returns:
            Counts of what this pass did.
        """
        jobs = await self._control.reliability.pending_cleanup_jobs(
            tenant_id=tenant_id,
            limit=limit,
        )
        return await self._run(jobs, tenant_id=tenant_id)

    async def _run(
        self,
        jobs: Sequence[ProjectionCleanupJob],
        *,
        tenant_id: str,
    ) -> ProjectionCleanupBatch:
        """Claim and clean each job, counting the outcomes."""
        logger.info(
            "Projection cleanup batch started jobs=%d",
            len(jobs),
        )
        claimed = completed = cancelled = failed = 0
        context = StorageOperationContext.system(tenant_id)
        for job in jobs:
            claim = await self._control.reliability.claim_cleanup(job.cleanup_job_id)
            if claim is None:
                continue
            claimed += 1
            outcome = await self._clean(claim, context=context)
            completed += outcome == "completed"
            cancelled += outcome == "cancelled"
            failed += outcome == "failed"
        batch = ProjectionCleanupBatch(
            claimed=claimed,
            completed=completed,
            cancelled=cancelled,
            failed=failed,
        )
        logger.info(
            "Projection cleanup batch completed jobs=%d claimed=%d completed=%d "
            "cancelled=%d failed=%d",
            len(jobs),
            batch.claimed,
            batch.completed,
            batch.cancelled,
            batch.failed,
        )
        return batch

    async def _clean(
        self,
        claim: ProjectionCleanupJob,
        *,
        context: StorageOperationContext,
    ) -> str:
        """Clean one claimed job and return ``completed``, ``cancelled``, ``failed`` or ``lost``.

        A job whose clean-up is cancelled goes back as failed before the cancellation
        leaves, so the next pass can claim it without waiting for its lease. A lost job
        belongs to another worker, so nothing is recorded on it. A failure is logged with
        its traceback, unless a store was unreachable.
        """
        try:
            return await self._delete_projections(claim, context=context)
        except asyncio.CancelledError:
            await self._give_back(claim)
            raise
        except _ClaimLostError:
            return _log_lost(claim)
        except Exception as error:
            logger.error(
                "Projection cleanup failed cleanup_id=%s document_id=%s "
                "document_version_id=%s error_type=%s",
                claim.cleanup_job_id,
                claim.document_id,
                claim.document_version_id,
                type(error).__name__,
                exc_info=not isinstance(error, HarborUnavailableError),
            )
            recorded = await self._control.reliability.fail_cleanup(
                claim,
                safe_error_code=(f"projection_cleanup_{type(error).__name__.lower()}"),
            )
            return "failed" if recorded else _log_lost(claim)

    async def _delete_projections(
        self,
        claim: ProjectionCleanupJob,
        *,
        context: StorageOperationContext,
    ) -> str:
        """Delete the version's points and graph records, or cancel the job of an active one.

        Args:
            claim: The claimed job of the version.
            context: Tenant whose stores are changed.

        Returns:
            ``completed`` or ``cancelled``.

        Raises:
            _ClaimLostError: Another worker has taken the job over.
        """
        reliability = self._control.reliability
        version_id = str(claim.document_version_id)
        active = await self._control.document_versions.active_versions([str(claim.document_id)])
        active_version = active.get(str(claim.document_id))
        active_version_id = (
            str(active_version.document_version_id) if active_version is not None else None
        )
        if not self._policy.may_delete(
            document_version_id=version_id,
            active_version_id=active_version_id,
        ):
            _require_claim(
                still_held=await reliability.cancel_cleanup(
                    claim, safe_reason_code="document_version_is_active"
                )
            )
            logger.info(
                "Projection cleanup cancelled cleanup_id=%s document_id=%s "
                "document_version_id=%s reason=document_version_is_active",
                claim.cleanup_job_id,
                claim.document_id,
                version_id,
            )
            return "cancelled"
        manifest = await reliability.projection_manifest(version_id)
        if manifest is not None:
            _require_claim(still_held=await reliability.renew_cleanup(claim))
            await self._vector_store.delete_manifest(
                manifest,
                context=context,
            )
        _require_claim(still_held=await reliability.renew_cleanup(claim))
        await self._graph_store.delete_version(
            version_id,
            context=context,
        )
        _require_claim(still_held=await reliability.complete_cleanup(claim))
        logger.info(
            "Projection cleanup completed cleanup_id=%s document_id=%s document_version_id=%s",
            claim.cleanup_job_id,
            claim.document_id,
            version_id,
        )
        return "completed"

    async def _give_back(self, claim: ProjectionCleanupJob) -> None:
        """Mark a cancelled job failed; a second cancellation does not stop the write.

        An error is only logged, because the cancellation must still reach the caller. The
        job is then claimable once its lease ends.
        """
        try:
            await asyncio.shield(
                self._control.reliability.fail_cleanup(
                    claim, safe_error_code="projection_cleanup_interrupted"
                )
            )
        except Exception as error:
            logger.error(
                "Projection cleanup could not be given back cleanup_id=%s error_type=%s",
                claim.cleanup_job_id,
                type(error).__name__,
                exc_info=True,
            )


def _require_claim(*, still_held: bool) -> None:
    """Raise ``_ClaimLostError`` when the job's last change found it under another claim."""
    if not still_held:
        raise _ClaimLostError


def _log_lost(claim: ProjectionCleanupJob) -> str:
    """Log a job that another worker took over, and return its outcome."""
    logger.warning(
        "Projection cleanup lost its claim cleanup_id=%s document_id=%s "
        "document_version_id=%s attempt=%d",
        claim.cleanup_job_id,
        claim.document_id,
        claim.document_version_id,
        claim.attempt_count,
    )
    return "lost"
