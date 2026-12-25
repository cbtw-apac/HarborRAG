"""Document failures and projection cleanup jobs of the ingestion control plane.

A cleanup job belongs to the worker that claimed it until it finishes, fails or outlives
its lease. The job's attempt count tells one claim from the next, so a worker that lost its
job can neither renew nor end it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.base import utc_now
from harborrag_core.chunking import encoded_identifier
from harborrag_core.contracts import HarborNotFoundError
from harborrag_core.ingestion import (
    CleanupJobState,
    DocumentFailure,
    DocumentVersionState,
    ProjectionCleanupJob,
    ProjectionManifest,
)

from .row_mapping import cleanup_job_from_row
from .schema import (
    DOCUMENT_FAILURES,
    DOCUMENT_VERSIONS,
    DOCUMENTS,
    PROJECTION_CLEANUP_JOBS,
    PROJECTION_MANIFESTS,
    SOURCE_ITEMS,
)

CLEANUP_LEASE_SECONDS = 3600.0
"""How long a claimed cleanup job stays with its worker before another may claim it.

A worker claims a job right before it cleans one version and renews the claim before each
delete, and every store call times out on its own. So only a worker that died or was
suspended leaves a job claimed this long.
"""


class IngestionReliabilityRepository:
    """Persist safe failures and version-addressed cleanup work.

    Args:
        client: Client of the control database.
    """

    def __init__(self, client: SQLAlchemyDBClient) -> None:
        self._client = client

    async def record_failure(self, failure: DocumentFailure) -> None:
        """Store a failure, or count one more attempt of the same failure."""
        failure_id = encoded_identifier(
            "document-failure",
            {
                "document_version_id": str(failure.document_version_id),
                "failed_stage": failure.failed_stage,
                "safe_error_code": failure.safe_error_code,
            },
        )
        now = utc_now()
        artifacts = [reference.model_dump(mode="json") for reference in failure.artifact_references]
        manifest = (
            failure.projection_manifest_reference.model_dump(mode="json")
            if failure.projection_manifest_reference is not None
            else None
        )
        async with self._client.sessions.begin() as session:
            result = await session.execute(
                select(DOCUMENT_FAILURES)
                .where(DOCUMENT_FAILURES.c.failure_id == failure_id)
                .with_for_update()
            )
            row = result.mappings().one_or_none()
            if row is None:
                await session.execute(
                    insert(DOCUMENT_FAILURES).values(
                        failure_id=failure_id,
                        document_id=str(failure.document_id),
                        document_version_id=str(failure.document_version_id),
                        failed_stage=failure.failed_stage,
                        failure_category=failure.category.value,
                        retryable=failure.retryable,
                        safe_error_code=failure.safe_error_code,
                        artifact_references=artifacts,
                        projection_manifest_reference=manifest,
                        first_failure_at=now,
                        last_failure_at=now,
                        attempt_count=1,
                    )
                )
                return
            await session.execute(
                update(DOCUMENT_FAILURES)
                .where(DOCUMENT_FAILURES.c.failure_id == failure_id)
                .values(
                    retryable=failure.retryable,
                    artifact_references=artifacts,
                    projection_manifest_reference=manifest,
                    last_failure_at=now,
                    attempt_count=row["attempt_count"] + 1,
                )
            )

    async def enqueue_cleanup(
        self,
        *,
        document_id: str,
        document_version_id: str,
    ) -> ProjectionCleanupJob:
        """Queue the cleanup of a version's projections; safe to call again.

        A finished or cancelled job is opened again, unless retention has started to purge
        the version. An unfinished job stays as it is.

        Args:
            document_id: Document the version belongs to.
            document_version_id: Version whose points and graph records go.

        Returns:
            The version's one cleanup job.
        """
        async with self._client.sessions.begin() as session:
            await open_cleanup_job(
                session,
                document_id=document_id,
                document_version_id=document_version_id,
                now=utc_now(),
            )
            result = await session.execute(
                select(PROJECTION_CLEANUP_JOBS).where(
                    PROJECTION_CLEANUP_JOBS.c.document_version_id == document_version_id
                )
            )
            return cleanup_job_from_row(result.mappings().one())

    async def pending_cleanup_jobs(
        self,
        *,
        tenant_id: str,
        limit: int = 100,
        document_ids: Sequence[str] | None = None,
        source_scope_id: str | None = None,
    ) -> tuple[ProjectionCleanupJob, ...]:
        """List the jobs a worker may claim now, oldest first.

        The caller runs every returned job under its own tenant's storage context. A job of
        another tenant would delete nothing there and still be marked completed, so none is
        returned.

        Args:
            tenant_id: Tenant whose documents the jobs clean.
            limit: Maximum jobs to return, from 1 to 1000.
            document_ids: Keep only the jobs of these documents.
            source_scope_id: Keep only the jobs of this scope; not with ``document_ids``.

        Returns:
            Pending and failed jobs, and running ones whose worker outlived its lease.
        """
        if not tenant_id.strip():
            raise ValueError("cleanup tenant_id must be non-empty")
        if not 1 <= limit <= 1_000:
            raise ValueError("cleanup job limit must be between 1 and 1000")
        if document_ids is not None and source_scope_id is not None:
            raise ValueError("cleanup jobs can be filtered by documents or source scope, not both")
        if source_scope_id is not None and not source_scope_id.strip():
            raise ValueError("cleanup source_scope_id must be non-empty")
        if document_ids is not None and not document_ids:
            return ()
        statement = (
            select(PROJECTION_CLEANUP_JOBS)
            .join(DOCUMENTS, DOCUMENTS.c.document_id == PROJECTION_CLEANUP_JOBS.c.document_id)
            .where(
                DOCUMENTS.c.tenant_id == tenant_id,
                _claimable(utc_now()),
            )
        )
        if document_ids is not None:
            statement = statement.where(
                PROJECTION_CLEANUP_JOBS.c.document_id.in_(tuple(dict.fromkeys(document_ids)))
            )
        elif source_scope_id is not None:
            statement = statement.join(
                SOURCE_ITEMS,
                SOURCE_ITEMS.c.document_id == PROJECTION_CLEANUP_JOBS.c.document_id,
            ).where(SOURCE_ITEMS.c.source_scope_id == source_scope_id)
        async with self._client.sessions() as session:
            result = await session.execute(
                statement.distinct().order_by(PROJECTION_CLEANUP_JOBS.c.created_at).limit(limit)
            )
            return tuple(cleanup_job_from_row(row) for row in result.mappings().all())

    async def cleanup_for_version(
        self,
        document_version_id: str,
    ) -> ProjectionCleanupJob | None:
        """Return the version's cleanup job, or None when none was queued."""
        async with self._client.sessions() as session:
            result = await session.execute(
                select(PROJECTION_CLEANUP_JOBS).where(
                    PROJECTION_CLEANUP_JOBS.c.document_version_id == document_version_id
                )
            )
            row = result.mappings().one_or_none()
            return cleanup_job_from_row(row) if row is not None else None

    async def claim_cleanup(self, cleanup_job_id: str) -> ProjectionCleanupJob | None:
        """Atomically claim a job so only one worker deletes a version.

        A pending or failed job is claimable, and so is a running one whose worker has held
        it longer than ``CLEANUP_LEASE_SECONDS``.

        Args:
            cleanup_job_id: Job to claim.

        Returns:
            The claimed job, or None when another worker holds it or it has ended. Each
            claim has its own ``attempt_count``, which tells it from a later one.

        Raises:
            HarborNotFoundError: No such job exists.
        """
        now = utc_now()
        async with self._client.sessions.begin() as session:
            result = await session.execute(
                select(PROJECTION_CLEANUP_JOBS, _claimable(now).label("claimable"))
                .where(PROJECTION_CLEANUP_JOBS.c.cleanup_job_id == cleanup_job_id)
                .with_for_update()
            )
            row = result.mappings().one_or_none()
            if row is None:
                raise HarborNotFoundError(
                    f"projection cleanup job does not exist: {cleanup_job_id}"
                )
            if not row["claimable"]:
                return None
            claim = cleanup_job_from_row(row).model_copy(
                update={
                    "status": CleanupJobState.RUNNING,
                    "attempt_count": row["attempt_count"] + 1,
                    "last_error_code": None,
                }
            )
            await session.execute(
                update(PROJECTION_CLEANUP_JOBS)
                .where(PROJECTION_CLEANUP_JOBS.c.cleanup_job_id == cleanup_job_id)
                .values(
                    status=claim.status.value,
                    attempt_count=claim.attempt_count,
                    last_error_code=claim.last_error_code,
                    updated_at=now,
                )
            )
            return claim

    async def renew_cleanup(self, claim: ProjectionCleanupJob) -> bool:
        """Start the claim's lease again; False when another worker has taken the job over."""
        return await self._update_claimed(claim, {"updated_at": utc_now()})

    async def complete_cleanup(self, claim: ProjectionCleanupJob) -> bool:
        """Mark a job completed once its version's projections are deleted.

        Args:
            claim: The job as ``claim_cleanup`` returned it.

        Returns:
            False, changing nothing, when the worker no longer holds the job.
        """
        now = utc_now()
        return await self._update_claimed(
            claim,
            {
                "status": CleanupJobState.COMPLETED.value,
                "last_error_code": None,
                "completed_at": now,
                "updated_at": now,
            },
        )

    async def cancel_cleanup(
        self,
        claim: ProjectionCleanupJob,
        *,
        safe_reason_code: str,
    ) -> bool:
        """Mark a job cancelled, so no pass runs it until it is queued again.

        Args:
            claim: The job as ``claim_cleanup`` returned it.
            safe_reason_code: Why, without any content. A replay cancels without one.

        Returns:
            False, changing nothing, when the worker no longer holds the job.
        """
        if not safe_reason_code.strip():
            raise ValueError("cleanup safe_reason_code must be non-empty")
        now = utc_now()
        return await self._update_claimed(
            claim,
            {
                "status": CleanupJobState.CANCELLED.value,
                "last_error_code": safe_reason_code,
                "completed_at": now,
                "updated_at": now,
            },
        )

    async def fail_cleanup(
        self,
        claim: ProjectionCleanupJob,
        *,
        safe_error_code: str,
    ) -> bool:
        """Mark a job failed, so the next pass can claim it.

        Args:
            claim: The job as ``claim_cleanup`` returned it.
            safe_error_code: What failed, without any content.

        Returns:
            False, changing nothing, when the worker no longer holds the job.
        """
        if not safe_error_code.strip():
            raise ValueError("cleanup safe_error_code must be non-empty")
        return await self._update_claimed(
            claim,
            {
                "status": CleanupJobState.FAILED.value,
                "last_error_code": safe_error_code,
                "updated_at": utc_now(),
            },
        )

    async def projection_manifest(
        self,
        document_version_id: str,
    ) -> ProjectionManifest | None:
        """Return the record of what the version stored, or None before it was indexed."""
        async with self._client.sessions() as session:
            result = await session.execute(
                select(PROJECTION_MANIFESTS.c.manifest).where(
                    PROJECTION_MANIFESTS.c.document_version_id == document_version_id
                )
            )
            value = result.scalar_one_or_none()
            return ProjectionManifest.model_validate(value) if value is not None else None

    async def _update_claimed(
        self, claim: ProjectionCleanupJob, values: Mapping[str, object]
    ) -> bool:
        """Change the claimed job, unless it ended or a later attempt runs it."""
        jobs = PROJECTION_CLEANUP_JOBS
        async with self._client.sessions.begin() as session:
            claimed = await session.scalar(
                update(jobs)
                .where(
                    jobs.c.cleanup_job_id == claim.cleanup_job_id,
                    jobs.c.status == CleanupJobState.RUNNING.value,
                    jobs.c.attempt_count == claim.attempt_count,
                )
                .values(**values)
                .returning(jobs.c.cleanup_job_id)
            )
        return claimed is not None


async def open_cleanup_job(
    session: AsyncSession, *, document_id: str, document_version_id: str, now: datetime
) -> bool:
    """Queue the cleanup of a version's projections in the caller's transaction.

    A version has one job. A finished or cancelled one is opened again, unless retention
    has started to purge the version. An unfinished one stays as it is.

    Args:
        session: Transaction the job is written in.
        document_id: Document the version belongs to.
        document_version_id: Version whose points and graph records go.
        now: Time to stamp the job with.

    Returns:
        Whether the job was created or opened again.
    """
    jobs = PROJECTION_CLEANUP_JOBS
    result = await session.execute(
        select(jobs.c.cleanup_job_id, jobs.c.status).where(
            jobs.c.document_version_id == document_version_id
        )
    )
    job = result.mappings().one_or_none()
    if job is None:
        cleanup_job_id = encoded_identifier(
            "projection-cleanup",
            {"document_id": document_id, "document_version_id": document_version_id},
        )
        await session.execute(
            insert(jobs).values(
                cleanup_job_id=cleanup_job_id,
                document_id=document_id,
                document_version_id=document_version_id,
                status=CleanupJobState.PENDING.value,
                attempt_count=0,
                created_at=now,
                updated_at=now,
            )
        )
        return True
    ended = job["status"] in {CleanupJobState.CANCELLED.value, CleanupJobState.COMPLETED.value}
    if not ended or await _held_by_retention(session, document_version_id):
        return False
    await session.execute(
        update(jobs)
        .where(jobs.c.cleanup_job_id == job["cleanup_job_id"])
        .values(
            status=CleanupJobState.PENDING.value,
            last_error_code=None,
            completed_at=None,
            updated_at=now,
        )
    )
    return True


def _claimable(now: datetime) -> ColumnElement[bool]:
    """Match the jobs a worker may claim at ``now``: unowned ones and those past their lease."""
    jobs = PROJECTION_CLEANUP_JOBS
    return or_(
        jobs.c.status.in_((CleanupJobState.PENDING.value, CleanupJobState.FAILED.value)),
        and_(
            jobs.c.status == CleanupJobState.RUNNING.value,
            jobs.c.updated_at < now - timedelta(seconds=CLEANUP_LEASE_SECONDS),
        ),
    )


async def _held_by_retention(session: AsyncSession, document_version_id: str) -> bool:
    """Whether the retention purge owns the version, so its completed cleanup stays.

    The purge selects only versions whose cleanup COMPLETED. Re-opening that job for
    a PURGING version would hide an interrupted purge from every later run.
    """
    status = await session.scalar(
        select(DOCUMENT_VERSIONS.c.status).where(
            DOCUMENT_VERSIONS.c.document_version_id == document_version_id
        )
    )
    return status in {DocumentVersionState.PURGING.value, DocumentVersionState.PURGED.value}
