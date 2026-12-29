"""Facade for source discovery, dispatch, retry, and finalization.

Every terminal summary stored here replaces the task's summary, so each one
keeps the discovery skip counts that status views read after the run ends and
the progress bridge's state.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping

from harborrag_adapters.connectors.base import BaseConnector
from harborrag_adapters.connectors.harbor_connector import HarborConnector
from harborrag_adapters.repositories.database import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.errors import HarborStorageValidationError
from harborrag_core.ingestion import (
    SUBMISSION_STATE_KEY,
    IngestionTaskState,
    ProcessingProfile,
    SubmissionState,
)
from harborrag_core.ingestion.failure_details import DESTINATION_BLOCKED, public_failure_detail
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.ingestion.source.models import (
    DISCOVERY_SKIPS_KEY,
    PlannedDocuments,
    RelationRepairProgress,
    SourceDiscoveryPage,
    SourceDiscoveryRun,
    SourceDispatchSummary,
    SourceIngestionOutcome,
    SourceIngestionRequest,
)
from harborrag_engine.ingestion.source.tasks import pending_source_task, source_scan_id

from ...errors import VectorIndexSchemaError
from ..failure_classification import ingestion_failure_classifier
from ..maintenance.relation_repair import GraphRelationRepairService
from .discovery import SourceDiscoveryPlanner
from .documents import SourceDocumentService
from .finalization import SourceFinalizationService
from .operations import SourceDocumentOperations
from .retry import SourceRetryService
from .skips import carried_discovery_skips, carried_progress_state, run_skip_summary

logger = logging.getLogger("harborrag.runtime.ingestion.source")


class ProcessingProfileMismatchError(ValueError):
    """A submitted processing profile differs from the one this worker builds."""


_PROCESSING_FIELDS = tuple(ProcessingProfile.model_fields)


def check_processing_profile(
    submitted: object,
    expected: ProcessingProfile,
) -> None:
    """Fail when a submitted processing identity differs from the worker's own build.

    A worker that accepts a foreign identity stamps it on the documents it builds, and a
    later scan then skips them as unchanged. Compare every field, so a missing or extra
    field cannot pass.

    Raises:
        ProcessingProfileMismatchError: One or more fields differ.
    """
    differing = [
        name
        for name in _PROCESSING_FIELDS
        if getattr(submitted, name, None) != getattr(expected, name)
    ]
    if differing:
        raise ProcessingProfileMismatchError(
            "submitted processing profile does not match this worker's build; "
            f"differing fields: {', '.join(differing)}. Drain workers built before the "
            "submission, then submit again."
        )


class SourceIngestionService(SourceDocumentOperations):
    """Coordinate authoritative discovery and bounded document dispatch.

    Args:
        control: Control-plane database that holds tasks, scans and results.
        documents: Release service that ingests one document.
        relations: Graph relation repair. Without it, finalization skips repair.
        expected_processing: Builds this worker's processing profile for a run's
            run settings. Submitted runs are checked against it. ``None`` skips the check.
    """

    def __init__(
        self,
        *,
        control: IngestionControlPlaneDatabase,
        documents: DocumentReleaseService,
        relations: GraphRelationRepairService | None = None,
        expected_processing: Callable[[RunSettings | None], ProcessingProfile] | None = None,
    ) -> None:
        """Share one control plane across discovery, dispatch, retries and finalization."""
        self._control = control
        self._documents = documents
        self._expected_processing = expected_processing
        self._failures = ingestion_failure_classifier()
        self._discovery = SourceDiscoveryPlanner(control)
        self._document_results = SourceDocumentService(
            control=control,
            documents=documents,
        )
        self._retries = SourceRetryService(
            control=control,
            documents=documents,
            document_results=self._document_results,
        )
        self._finalization = SourceFinalizationService(
            control=control,
            relations=relations,
        )

    def require_expected_processing(
        self,
        processing: object,
        run_settings: RunSettings | None,
    ) -> None:
        """Check a submitted processing identity against this worker's build, when enabled.

        Raises:
            ProcessingProfileMismatchError: The submitted identity differs from this worker's.
        """
        if self._expected_processing is None:
            return
        check_processing_profile(processing, self._expected_processing(run_settings))

    async def ingest(
        self,
        request: SourceIngestionRequest,
        connector: BaseConnector | HarborConnector,
    ) -> SourceIngestionOutcome:
        """Discover, dispatch and finalize one source run in this process.

        A cancellation, such as Ctrl-C on a direct run, cancels the task before it
        propagates. Left RUNNING, the run's scan would block every later scan of
        the scope, and a PENDING task would look like an unsubmitted durable run.
        Any other error marks the task failed. A failure to record either outcome
        is logged and never hides the run's own error.

        Args:
            request: The source run to execute.
            connector: Connector that reads the source.

        Returns:
            The run's final outcome.
        """
        self.require_expected_processing(request.processing, request.run_settings)
        log_event(
            logger,
            "ingestion.source_started",
            task_id=request.task_id,
            connector_type=request.connector_type.value,
            concurrency_count=request.document_concurrency,
        )
        stage = "discovery"
        try:
            discovery = await self.discover(request, connector)
            log_event(
                logger,
                "ingestion.discovery_completed",
                task_id=request.task_id,
                scan_id=discovery.scan_id,
                documents_count=len(discovery.planned),
            )
            stage = "dispatch"
            results = await self._dispatch(
                request,
                connector,
                discovery.planned,
            )
            stage = "finalization"
            outcome = await self.finish(
                request,
                scan_id=discovery.scan_id,
                planned=PlannedDocuments.of(discovery.planned),
                summary=SourceDispatchSummary.from_results(results),
            )
        except asyncio.CancelledError:
            log_event(
                logger,
                "ingestion.source_interrupted",
                level=logging.WARNING,
                task_id=request.task_id,
                stage=stage,
            )
            try:
                await self.cancel(request.task_id)
            except Exception as persist_error:  # noqa: BLE001 - never mask the cancellation itself
                log_failure(
                    logger,
                    "ingestion.source_cancel_record_failed",
                    persist_error,
                    task_id=request.task_id,
                )
            raise
        except Exception as error:
            stage = _failure_stage(error, stage)
            log_failure(
                logger,
                "ingestion.source_failed",
                error,
                FailureKind.CLASSIFIED,
                task_id=request.task_id,
                connector_type=request.connector_type.value,
                stage=stage,
            )
            try:
                failure = self._failures.classify(stage, error)
                # Preserve the established inline codes for all other failures.
                code = (
                    failure.code
                    if failure.code == DESTINATION_BLOCKED
                    else f"{stage}_{type(error).__name__.lower()}"
                )
                await self.fail(
                    request.task_id,
                    error_code=code,
                    stage=stage,
                    detail=failure.detail,
                )
            except Exception as persist_error:  # noqa: BLE001 - never mask the run's own error
                log_failure(
                    logger,
                    "ingestion.source_failure_record_failed",
                    persist_error,
                    task_id=request.task_id,
                )
            raise
        log_event(
            logger,
            "ingestion.source_completed",
            task_id=outcome.task_id,
            scan_id=outcome.scan_id,
            status=outcome.status.value,
            discovered_count=outcome.discovered,
            published_count=outcome.published,
            unchanged_count=outcome.unchanged,
            failed_count=outcome.failed,
            removals_count=len(outcome.removal_candidates),
        )
        return outcome

    async def cancel(self, task_id: str) -> None:
        """Converge a graceful workflow cancellation on durable task state.

        The open scan is cancelled first, so a cancel during discovery cannot
        block later scans of the scope. The task keeps its summary, with the
        skips counted so far at discovery and per document.
        """
        if await self._control.source_scans.cancel_if_started(source_scan_id(task_id)):
            log_event(logger, "ingestion.source_scan_cancelled", task_id=task_id)
        task = await self._control.tasks.get(task_id)
        if task is None or task.status == IngestionTaskState.CANCELLED:
            log_event(
                logger,
                "ingestion.source_cancel_skipped",
                level=logging.DEBUG,
                task_id=task_id,
                reason="missing_or_cancelled",
            )
            return
        if task.status in {
            IngestionTaskState.COMPLETED,
            IngestionTaskState.PARTIAL,
            IngestionTaskState.FAILED,
        }:
            log_event(
                logger,
                "ingestion.source_cancel_skipped",
                level=logging.DEBUG,
                task_id=task_id,
                reason="terminal",
                status=task.status.value,
            )
            return
        await self._control.tasks.transition(
            task_id,
            IngestionTaskState.CANCELLED,
            summary={
                **task.summary,
                **await run_skip_summary(self._control, task_id),
                "cancelled_at_safe_boundary": True,
            },
        )
        log_event(logger, "ingestion.source_cancelled", task_id=task_id)

    async def is_cancelled(self, task_id: str) -> bool:
        """Return whether the task is recorded cancelled, as a Temporal cancel records it."""
        task = await self._control.tasks.get(task_id)
        return task is not None and task.status is IngestionTaskState.CANCELLED

    async def pause(self, task_id: str) -> None:
        """Pause a running ingestion task; a missing or paused task is left as is."""
        task = await self._control.tasks.get(task_id)
        if task is None or task.status == IngestionTaskState.PAUSED:
            return
        if task.status == IngestionTaskState.RUNNING:
            await self._control.tasks.transition(task_id, IngestionTaskState.PAUSED)

    async def resume(self, task_id: str) -> None:
        """Resume a paused ingestion task; a missing or running task is left as is."""
        task = await self._control.tasks.get(task_id)
        if task is None or task.status == IngestionTaskState.RUNNING:
            return
        if task.status == IngestionTaskState.PAUSED:
            await self._control.tasks.transition(task_id, IngestionTaskState.RUNNING)

    async def fail(
        self,
        task_id: str,
        *,
        error_code: str,
        stage: str = "discovery",
        detail: str | None = None,
    ) -> None:
        """Persist a terminal source failure and any approved destination guidance.

        The failed task keeps the counts of what discovery skipped, so status
        views still show them, and the progress bridge's state. When finalization
        recorded the stage it failed in, the task keeps that summary instead and
        ``stage`` is ignored. A task that already ended is left as it is.

        Args:
            task_id: Source task whose scan should close.
            error_code: Durable failure category for the run.
            stage: Stage that failed when finalization did not record one.
            detail: Candidate policy guidance from the executor or a replayed activity.
        """
        await self._control.source_scans.fail_if_started(
            source_scan_id(task_id),
            safe_reason=error_code,
        )
        task = await self._control.tasks.get(task_id)
        if task is None or task.status in {
            IngestionTaskState.COMPLETED,
            IngestionTaskState.PARTIAL,
            IngestionTaskState.FAILED,
            IngestionTaskState.CANCELLED,
        }:
            log_event(
                logger,
                "ingestion.source_fail_skipped",
                level=logging.DEBUG,
                task_id=task_id,
                error_code=error_code,
                reason="terminal",
            )
            return
        detail = public_failure_detail(error_code, detail)
        summary = (
            dict(task.summary)
            if _finalization_failed(task.summary)
            else {
                "failed_stage": stage,
                **carried_discovery_skips(task.summary),
                **carried_progress_state(task.summary),
            }
        )
        summary["error_code"] = error_code
        if detail is None:
            summary.pop("error_detail", None)
        else:
            summary["error_detail"] = detail
        await self._control.tasks.transition(
            task_id,
            IngestionTaskState.FAILED,
            summary=summary,
        )
        log_event(
            logger,
            "ingestion.source_marked_failed",
            level=logging.WARNING,
            task_id=task_id,
            error_code=error_code,
        )

    async def discover(
        self,
        request: SourceIngestionRequest,
        connector: BaseConnector | HarborConnector,
    ) -> SourceDiscoveryRun:
        """Run and persist an authoritative descriptor-only source scan."""
        discovery = await self.prepare_discovery(request, connector)
        await self.complete_discovery(discovery.scan_id)
        return discovery

    async def prepare_discovery(
        self,
        request: SourceIngestionRequest,
        connector: BaseConnector | HarborConnector,
    ) -> SourceDiscoveryRun:
        """Discover descriptors while leaving the scan open for plan persistence."""
        scan_id = await self.begin_discovery(request)
        planned = await self._discovery.discover(
            request,
            connector,
            scan_id=scan_id,
        )
        log_event(
            logger,
            "ingestion.discovery_plan_persisted",
            level=logging.DEBUG,
            task_id=request.task_id,
            scan_id=scan_id,
            documents_count=len(planned),
        )
        return SourceDiscoveryRun(scan_id=scan_id, planned=planned)

    async def begin_discovery(self, request: SourceIngestionRequest) -> str:
        """Create or resume the deterministic authoritative scan."""
        await self._initialize(request)
        return await self._control.source_scans.start(
            request.source_scope_id,
            scan_id=source_scan_id(request.task_id),
        )

    async def discover_page(
        self,
        request: SourceIngestionRequest,
        connector: BaseConnector | HarborConnector,
        *,
        scan_id: str,
        cursor: str | None,
        page_size: int | None = None,
    ) -> SourceDiscoveryPage:
        """Persist one native provider page without completing the scan."""
        return await self._discovery.discover_page(
            request,
            connector,
            scan_id=scan_id,
            cursor=cursor,
            page_size=page_size,
        )

    async def record_discovery_progress(
        self,
        task_id: str,
        *,
        root_count: int,
        document_count: int,
        page_count: int,
    ) -> None:
        """Record discovery counts on the task summary."""
        await self._control.tasks.update_summary(
            task_id,
            {
                "stage": "DISCOVERING",
                "discovery_pages": page_count,
                "discovery_roots": root_count,
                "discovered": document_count,
                "admitted": document_count,
            },
        )

    async def complete_discovery(self, scan_id: str) -> None:
        """Make a scan authoritative after its dispatch plan is durable."""
        await self._control.source_scans.complete(scan_id)
        log_event(
            logger, "ingestion.discovery_scan_completed", level=logging.DEBUG, scan_id=scan_id
        )

    async def discovery_skip_counts(self, task_id: str) -> dict[str, int]:
        """Return the discovery-time skip counts recorded on the task so far."""
        task = await self._control.tasks.get(task_id)
        if task is None:
            return {}
        reasons = task.summary.get(DISCOVERY_SKIPS_KEY)
        if not isinstance(reasons, Mapping):
            return {}
        return {
            str(reason): int(count)
            for reason, count in reasons.items()
            if isinstance(count, int) and not isinstance(count, bool)
        }

    async def record_discovery_planned(self, task_id: str, document_count: int) -> None:
        """Expose durable coarse progress without leaking workflow activities."""
        await self._control.tasks.update_summary(
            task_id,
            {
                "stage": "PROCESSING_DOCUMENTS",
                "discovered": document_count,
                "admitted": document_count,
            },
        )

    async def finish(
        self,
        request: SourceIngestionRequest,
        *,
        scan_id: str,
        planned: PlannedDocuments,
        summary: SourceDispatchSummary,
        repair_progress: RelationRepairProgress | None = None,
    ) -> SourceIngestionOutcome:
        """Close the source ingestion once every planned document has an outcome."""
        return await self._finalization.finish(
            request,
            scan_id=scan_id,
            planned=planned,
            summary=summary,
            repair_progress=repair_progress,
        )

    async def _initialize(self, request: SourceIngestionRequest) -> None:
        """Register the task and scan scope before discovery starts.

        The task executes in this process, so it is never awaiting submission: the marker keeps the
        API outbox from re-submitting it if it stops while PENDING. A row a durable start registered
        already exists and keeps its summary. The marker is set after the task exists and runs, so a
        provisioning failure can be recorded.
        """
        await self._control.source_scans.register_scope(
            tenant_id=request.tenant_id,
            source_scope_id=request.source_scope_id,
            connector_type=request.connector_type.value,
            connection_id=request.connection_id,
            configuration_fingerprint=request.configuration_fingerprint,
        )
        await self._control.tasks.create(
            pending_source_task(request).model_copy(
                update={"summary": {SUBMISSION_STATE_KEY: SubmissionState.EXECUTOR.value}}
            )
        )
        await self._control.tasks.transition(
            request.task_id,
            IngestionTaskState.RUNNING,
        )
        try:
            await self._documents.provision(tenant_id=request.tenant_id)
        except HarborStorageValidationError as error:
            dimensions = _schema_mismatch_dimensions(error)
            if dimensions is None:
                raise
            raise VectorIndexSchemaError(_schema_mismatch_message(error, *dimensions)) from error


def _finalization_failed(summary: Mapping[str, object]) -> bool:
    """Return whether a finalization attempt recorded its failed stage on the task."""
    failed_stage = summary.get("failed_stage")
    return isinstance(failed_stage, str) and bool(failed_stage)


def _failure_stage(error: Exception, stage: str) -> str:
    """Return the stage to record for a run that failed while in ``stage``.

    Provisioning runs inside discovery's first step, but a vector index schema
    mismatch is a configuration fault, not a discovery one.
    """
    return "provision" if isinstance(error, VectorIndexSchemaError) else stage


def _schema_mismatch_dimensions(error: HarborStorageValidationError) -> tuple[int, int] | None:
    """Return both dimensions when ``error`` is the index schema mismatch, else None.

    Only that mismatch is a configuration verdict the operator can act on; other
    validation failures (an invalid tenant or index name, say) keep their type.
    """
    if error.context.operation != "ensure_index":
        return None
    existing = error.context.metadata.get("existing_dimension")
    configured = error.context.metadata.get("configured_dimension")
    if isinstance(existing, int) and isinstance(configured, int):
        return existing, configured
    return None


def _schema_mismatch_message(
    error: HarborStorageValidationError, existing: int, configured: int
) -> str:
    """Build the error text from authored words and the adapter's safe values only."""
    index = error.context.resource_name
    subject = f"Vector index {index!r}" if isinstance(index, str) and index else "The vector index"
    detail = (
        f"existing dimension {existing}, configured dimension {configured}"
        if existing != configured
        else f"dimension {existing}; the distance or vector names differ"
    )
    return (
        f"{subject} already exists with a different vector schema ({detail}). "
        "Configure the embedding model and dimension to match it, or use a new "
        "collection and re-ingest."
    )
