"""Temporal activities for source-level ingestion steps.

Each activity body runs inside ``ActivityObservability.boundary``, which logs its stage,
workflow, activity and attempt. Discovery and finalization also bind the source's tenant,
scope and connector type, so the events here add only the run's own IDs and counts.
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import AbstractContextManager
from datetime import timedelta
from time import perf_counter
from typing import cast

import temporalio
from temporalio import activity
from temporalio.api.workflowservice.v1 import (
    GetSystemInfoRequest,
    PauseWorkflowExecutionRequest,
    UnpauseWorkflowExecutionRequest,
)
from temporalio.client import Client
from temporalio.exceptions import ApplicationError, ApplicationErrorCategory
from temporalio.service import RPCError, RPCStatusCode

from harborrag_adapters.connectors.base import BaseConnector
from harborrag_adapters.connectors.harbor_connector import HarborConnector
from harborrag_core.contracts.errors import (
    HarborConflictError,
    LabelGap,
    MappingGap,
    SourceLabelsInvalidError,
    SourceMappingError,
)
from harborrag_core.ingestion.run_contracts import RunKind
from harborrag_core.observability.log_events import log_context, log_event
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion.source.models import (
    RelationRepairProgress,
    SourceDiscoveryRun,
    SourceDispatchSummary,
    SourceIngestionRequest,
    SourcePlanCheckpoint,
    SourcePlanIndex,
)
from harborrag_engine.ingestion.source.tasks import source_scan_id
from harborrag_runtime.ingestion.composition import IngestionRuntime
from harborrag_runtime.ingestion.connections import SourceLabelResolver
from harborrag_runtime.ingestion.source.service import ProcessingProfileMismatchError
from harborrag_runtime.ingestion.source.skips import run_skip_summary

from .activity_observability import ActivityObservability
from .conversion import to_artifact_reference, to_source_request, to_workflow_artifact
from .heartbeats import heartbeat_while, last_heartbeat_detail
from .schemas import (
    SourceBatchStatus,
    SourceCancellationInput,
    SourceCancellationResult,
    SourceDiscoveryResult,
    SourceFailureInput,
    SourceFinalizationInput,
    SourceIngestionInput,
    SourceIngestionResult,
    SourceIngestionStatus,
    SourcePauseInput,
    SourceResumeInput,
    WorkflowExecutionControlInput,
    reported_removal_candidates,
)

logger = logging.getLogger("harborrag.runtime.temporal.source_activities")
_CONTROL_IDENTITY = "harborrag-runtime"
"""Identity Temporal records for the pause controls this worker sends."""
_PAUSE_CONTROL_SETTLED = frozenset(
    {RPCStatusCode.FAILED_PRECONDITION, RPCStatusCode.NOT_FOUND, RPCStatusCode.UNIMPLEMENTED}
)
"""Statuses meaning the workflow is closed, already in the requested state, or not pausable."""

_NATIVE_PAUSE_RPC_BUDGET_SECONDS = 4
"""Seconds of RPC work that finish before the workflow's five-second native-pause activity times out."""
_NATIVE_PAUSE_RPC_TIMEOUT = timedelta(seconds=2)


def _version_at_least(version: str, minimum: tuple[int, int, int]) -> bool:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
    return match is not None and tuple(map(int, match.groups())) >= minimum


def require_label_resolver(runtime: IngestionRuntime) -> SourceLabelResolver:
    """Return the worker's resolver of connection labels.

    Args:
        runtime: The worker's ingestion runtime.

    Returns:
        The resolver the worker was built with.

    Raises:
        ApplicationError: Non-retryable, the worker was built without a connection store.
    """
    if runtime.source_labels is None:
        raise ApplicationError("worker has no connection store", non_retryable=True)
    return runtime.source_labels


class SourceActivitiesMixin:
    """Source discovery, cancellation, failure, and finalization activities.

    The class that mixes this in sets the runtime, the activity observability and the
    Temporal client.
    """

    _runtime: IngestionRuntime
    _observability: ActivityObservability
    _temporal_client: Client | None

    @activity.defn(name="harborrag.close_cancelled_source_execution")
    async def close_cancelled_source_execution(self) -> None:
        """Deliver native cancellation after the source workflow has drained and persisted."""
        if self._temporal_client is None:
            raise RuntimeError("Temporal client is required for workflow cancellation")
        info = activity.info()
        if info.workflow_id is None or info.workflow_run_id is None:
            raise RuntimeError("Source cancellation requires a workflow execution")
        await self._temporal_client.get_workflow_handle(
            info.workflow_id, run_id=info.workflow_run_id
        ).cancel()

    @activity.defn(name="harborrag.read_cancelled_source_result")
    async def read_cancelled_source_result(
        self, request: SourceCancellationInput
    ) -> SourceIngestionResult | None:
        """Read a scheduled source's graceful cancellation summary from its closed execution."""
        if self._temporal_client is None:
            raise RuntimeError("Temporal client is required to read a cancellation result")
        return cast(
            SourceIngestionResult | None,
            await self._temporal_client.get_workflow_handle(
                RunKind.SOURCE.workflow_id(request.task_id)
            ).query(
                "get_graceful_cancel_result", result_type=cast(type, SourceIngestionResult | None)
            ),
        )

    @activity.defn(name="harborrag.pause_workflow_execution")
    async def pause_workflow_execution(self, request: WorkflowExecutionControlInput) -> bool:
        """Return whether Temporal accepted the native pause for this execution."""
        if self._temporal_client is None:
            raise RuntimeError("Temporal client is required for workflow pause control")
        info = activity.info()
        try:
            async with asyncio.timeout(_NATIVE_PAUSE_RPC_BUDGET_SECONDS):
                if request.run_id and not await self._should_pause_source(
                    self._temporal_client, request
                ):
                    return False
                await self._temporal_client.workflow_service.pause_workflow_execution(
                    PauseWorkflowExecutionRequest(
                        namespace=self._temporal_client.namespace,
                        workflow_id=request.workflow_id,
                        run_id=request.run_id or "",
                        identity=_CONTROL_IDENTITY,
                        reason="Source ingestion pause requested",
                        request_id=f"{info.workflow_id}:{info.activity_id}",
                    ),
                    timeout=_NATIVE_PAUSE_RPC_TIMEOUT,
                )
        except RPCError as error:
            if error.status in _PAUSE_CONTROL_SETTLED:
                return False
            raise
        return True

    async def _should_pause_source(
        self, client: Client, request: WorkflowExecutionControlInput
    ) -> bool:
        if not await self._supports_native_pause(client):
            return False
        status = cast(
            SourceIngestionStatus,
            await client.get_workflow_handle(request.workflow_id, run_id=request.run_id).query(
                "get_status",
                result_type=SourceIngestionStatus,
                rpc_timeout=_NATIVE_PAUSE_RPC_TIMEOUT,
            ),
        )
        return status.native_pause_pending and status.paused and not status.cancel_requested

    @activity.defn(name="harborrag.pause_batch_execution")
    async def pause_batch_execution(self, request: WorkflowExecutionControlInput) -> None:
        """Natively pause a source batch child that its signal already paused.

        Mirrors the root's native pause so the Temporal UI shows the batch ``Paused`` too.
        It is skipped where native pause can strand a run (server < 1.32.2 or SDK < 1.37),
        and for a batch that a resume or cancel already released. A closed batch has
        nothing to pause.
        """
        if self._temporal_client is None:
            raise RuntimeError("Temporal client is required for workflow pause control")
        client = self._temporal_client
        info = activity.info()
        try:
            async with asyncio.timeout(_NATIVE_PAUSE_RPC_BUDGET_SECONDS):
                if not await self._supports_native_pause(client):
                    return
                status = cast(
                    SourceBatchStatus,
                    await client.get_workflow_handle(request.workflow_id).query(
                        "get_status",
                        result_type=SourceBatchStatus,
                        rpc_timeout=_NATIVE_PAUSE_RPC_TIMEOUT,
                    ),
                )
                if not status.paused or status.cancel_requested:
                    return
                await client.workflow_service.pause_workflow_execution(
                    PauseWorkflowExecutionRequest(
                        namespace=client.namespace,
                        workflow_id=request.workflow_id,
                        identity=_CONTROL_IDENTITY,
                        reason="Source ingestion pause requested",
                        request_id=f"{info.workflow_id}:{info.activity_id}",
                    ),
                    timeout=_NATIVE_PAUSE_RPC_TIMEOUT,
                )
        except RPCError as error:
            if error.status in _PAUSE_CONTROL_SETTLED:
                return
            raise

    @staticmethod
    async def _supports_native_pause(client: Client) -> bool:
        if not _version_at_least(temporalio.__version__, (1, 37, 0)):
            return False
        system = await client.workflow_service.get_system_info(
            GetSystemInfoRequest(), timeout=_NATIVE_PAUSE_RPC_TIMEOUT
        )
        return _version_at_least(system.server_version, (1, 32, 2))

    @activity.defn(name="harborrag.unpause_workflow_execution")
    async def unpause_workflow_execution(self, request: WorkflowExecutionControlInput) -> None:
        """Unpause the workflow execution natively, treating a settled status as done."""
        if self._temporal_client is None:
            raise RuntimeError("Temporal client is required for workflow pause control")
        info = activity.info()
        try:
            await self._temporal_client.workflow_service.unpause_workflow_execution(
                UnpauseWorkflowExecutionRequest(
                    namespace=self._temporal_client.namespace,
                    workflow_id=request.workflow_id,
                    identity=_CONTROL_IDENTITY,
                    reason="Source ingestion resume requested",
                    request_id=f"{info.workflow_id}:{info.activity_id}",
                )
            )
        except RPCError as error:
            if error.status in _PAUSE_CONTROL_SETTLED:
                return
            raise

    @activity.defn(name="harborrag.discover_source_items")
    async def discover_source_items(
        self,
        source: SourceIngestionInput,
    ) -> SourceDiscoveryResult:
        """Discover the source's items and store the plan.

        The plan is its page index, written last. Paged discovery already persisted every page,
        and an unpaged one is paged here. Nothing writes, or holds, the whole plan at once.

        A Temporal cancel closes the run's scan and cancels the run within a second, but this
        attempt hears of it only at its next heartbeat. A walk of a cancelled run that meets its
        closed scan first stops without logging a failure, because nothing can use its result.

        Args:
            source: The source run to discover.

        Returns:
            The scan, its stored plan, its document count and its skips by reason.

        Raises:
            ApplicationError: Benign and non-retryable when the run was cancelled under the walk.
                Non-retryable, with type ``source_labels_invalid`` or
                ``source_mapping_invalid``, when the run carries no labels or its
                connection no longer maps to them. Neither touches the source.
        """
        with _source_log_context(source), self._observability.boundary("DiscoverSourceItems"):
            try:
                self._runtime.sources.require_expected_processing(
                    source.processing, source.run_settings
                )
                return await self._discover_source_items(source)
            except ProcessingProfileMismatchError as error:
                raise ApplicationError(
                    str(error),
                    type="processing_profile_mismatch",
                ) from error
            except HarborConflictError:
                if not await self._runtime.sources.is_cancelled(source.task_id):
                    raise
                log_event(
                    logger,
                    "ingestion.discovery_stopped",
                    reason="run_cancelled",
                    task_id=source.task_id,
                )
        raise ApplicationError(
            "source discovery stopped because the run was cancelled",
            type="source_discovery_cancelled",
            non_retryable=True,
            category=ApplicationErrorCategory.BENIGN,
        )

    async def _discover_source_items(self, source: SourceIngestionInput) -> SourceDiscoveryResult:
        """Check the run's labels, then replay the stored plan or walk the source."""
        await self._require_current_labels(source)
        log_event(
            logger,
            "ingestion.discovery_started",
            task_id=source.task_id,
            connection_id=source.connector_name,
        )
        request = to_source_request(source)
        context = StorageOperationContext.system(source.tenant_id)
        scan_id = source_scan_id(source.task_id)
        replay = await self._runtime.source_plans.find(
            task_id=source.task_id,
            scan_id=scan_id,
            context=context,
        )
        if replay is not None:
            replayed = await self._runtime.source_plans.documents(replay, context=context)
            await self._runtime.sources.complete_discovery(scan_id)
            await self._runtime.sources.record_discovery_planned(
                source.task_id,
                replayed.document_count,
            )
            self._observability.record_discovery(
                source.connector_type,
                replayed.document_count,
                replayed=True,
            )
            log_event(
                logger,
                "ingestion.discovery_plan_replayed",
                task_id=source.task_id,
                scan_id=scan_id,
                documents_count=replayed.document_count,
            )
            return SourceDiscoveryResult(
                scan_id=scan_id,
                plan_reference=to_workflow_artifact(replay),
                document_count=replayed.document_count,
                skipped_by_reason=await self._runtime.sources.discovery_skip_counts(source.task_id),
            )
        connector = await self._runtime.connector(
            tenant_id=source.tenant_id,
            task_id=source.task_id,
            configuration_fingerprint=source.configuration_fingerprint,
            run_settings=source.run_settings,
        )
        health = self._runtime.connection_health
        try:
            if bool(getattr(getattr(connector, "capabilities", None), "pagination", False)):
                discovery = await self._discover_checkpointed_pages(
                    source,
                    request=request,
                    connector=connector,
                    context=context,
                    scan_id=scan_id,
                )
            else:
                discovery = await heartbeat_while(
                    self._runtime.sources.prepare_discovery(
                        request,
                        connector,
                    ),
                    detail="discover-legacy-source",
                )
        except Exception as error:
            await health.record_failure(
                tenant_id=source.tenant_id, source_key=source.connection_id, error=error
            )
            raise
        await health.record_success(tenant_id=source.tenant_id, source_key=source.connection_id)
        if discovery.page_counts:
            index = SourcePlanIndex.from_page_counts(discovery.page_counts)
            reference = await self._runtime.source_plans.put_index(
                task_id=source.task_id,
                scan_id=discovery.scan_id,
                index=index,
                context=context,
            )
            document_count = index.document_count
        else:
            reference = await self._runtime.source_plans.put_pages_and_index(
                task_id=source.task_id,
                scan_id=discovery.scan_id,
                planned=discovery.planned,
                context=context,
            )
            document_count = len(discovery.planned)
        await self._runtime.sources.complete_discovery(discovery.scan_id)
        await self._runtime.sources.record_discovery_planned(
            source.task_id,
            document_count,
        )
        self._observability.record_discovery(
            source.connector_type,
            document_count,
            replayed=False,
        )
        log_event(
            logger,
            "ingestion.discovery_completed",
            task_id=source.task_id,
            scan_id=discovery.scan_id,
            documents_count=document_count,
        )
        return SourceDiscoveryResult(
            scan_id=discovery.scan_id,
            plan_reference=to_workflow_artifact(reference),
            document_count=document_count,
            skipped_by_reason=await self._runtime.sources.discovery_skip_counts(source.task_id),
        )

    async def _require_current_labels(self, source: SourceIngestionInput) -> None:
        """Refuse a run whose labels are missing or no longer match its connection.

        It runs before the plan lookup and before the connector is built, so a refused
        run reads no source and writes nothing. A run submitted before labels existed is
        refused, never stamped here.

        Args:
            source: The run, with the labels its submission resolved.

        Raises:
            SourceLabelsInvalidError: The run carries no labels.
            SourceMappingError: The connection maps to no labels now, or to other labels
                than when the run was submitted.
        """
        if source.labels is None:
            raise SourceLabelsInvalidError(LabelGap.RUN_UNLABELLED)
        current = await require_label_resolver(self._runtime).resolve(
            tenant_id=source.tenant_id, source_key=source.connection_id
        )
        if current != source.labels:
            raise SourceMappingError(MappingGap.CHANGED_SINCE_SUBMISSION)

    async def _discover_checkpointed_pages(
        self,
        source: SourceIngestionInput,
        *,
        request: SourceIngestionRequest,
        connector: BaseConnector | HarborConnector,
        context: StorageOperationContext,
        scan_id: str,
    ) -> SourceDiscoveryRun:
        """Resume native discovery from immutable per-page cursor checkpoints.

        Only page counts are kept: each page's documents are already in its
        checkpoint, and the plan index written from these counts is how every
        later reader finds them.
        """
        await self._runtime.sources.begin_discovery(request)
        document_count = 0
        page_counts: list[int] = []
        cursor: str | None = None
        root_count = 0
        page_number = 0
        while True:
            checkpoint_reference = await self._runtime.source_plans.find_page(
                task_id=source.task_id,
                scan_id=scan_id,
                page_number=page_number,
                context=context,
            )
            if checkpoint_reference is not None:
                checkpoint = await self._runtime.source_plans.get_page(
                    checkpoint_reference,
                    context=context,
                )
                page_planned = checkpoint.planned
                next_cursor = checkpoint.next_cursor
                replayed = True
                page_roots = checkpoint.root_count
                duration = 0.0
            else:
                started_at = perf_counter()
                remaining = (
                    request.query.limit - root_count if request.query.limit is not None else None
                )
                if remaining is not None and remaining <= 0:
                    return SourceDiscoveryRun(
                        scan_id=scan_id, planned=(), page_counts=tuple(page_counts)
                    )
                page = await heartbeat_while(
                    self._runtime.sources.discover_page(
                        request,
                        connector,
                        scan_id=scan_id,
                        cursor=cursor,
                        page_size=(
                            min(request.discovery_page_size, remaining)
                            if remaining is not None
                            else request.discovery_page_size
                        ),
                    ),
                    detail=f"discover-page:{page_number}",
                )
                duration = perf_counter() - started_at
                page_planned = page.planned
                next_cursor = (
                    None
                    if request.query.limit is not None
                    and root_count + page.root_count >= request.query.limit
                    else page.next_cursor
                )
                page_roots = page.root_count
                replayed = False
                checkpoint = SourcePlanCheckpoint(
                    planned=page_planned,
                    next_cursor=next_cursor,
                    root_count=page_roots,
                )
                await self._runtime.source_plans.put_page(
                    task_id=source.task_id,
                    scan_id=scan_id,
                    page_number=page_number,
                    checkpoint=checkpoint,
                    context=context,
                )
            self._observability.record_discovery_page(
                source.connector_type,
                root_count=page_roots,
                duration_seconds=duration,
                replayed=replayed,
            )
            document_count += len(page_planned)
            page_counts.append(len(page_planned))
            root_count += page_roots
            page_number += 1
            await self._runtime.sources.record_discovery_progress(
                source.task_id,
                root_count=root_count,
                document_count=document_count,
                page_count=page_number,
            )
            try:
                activity.heartbeat(
                    {
                        "stage": "discovery",
                        "page": page_number,
                        "roots": root_count,
                        "documents": document_count,
                        "replayed": replayed,
                    }
                )
            except RuntimeError:
                pass
            log_event(
                logger,
                "ingestion.discovery_page_checkpointed",
                mode="replayed" if replayed else "discovered",
                task_id=source.task_id,
                page_count=page_number,
                root_count=root_count,
                documents_count=document_count,
                duration_ms=round(duration * 1000, 1),
            )
            if next_cursor is None:
                return SourceDiscoveryRun(
                    scan_id=scan_id, planned=(), page_counts=tuple(page_counts)
                )
            if next_cursor == cursor:
                raise ValueError("connector returned a non-advancing discovery cursor")
            cursor = next_cursor

    @activity.defn(name="harborrag.cancel_source_ingestion")
    async def cancel_source_ingestion(
        self, request: SourceCancellationInput
    ) -> SourceCancellationResult:
        """Cancel the source ingestion and return its skips at discovery and per document."""
        with self._observability.boundary("CancelSourceIngestion"):
            await self._runtime.sources.cancel(request.task_id)
            skips = await run_skip_summary(self._runtime.control, request.task_id)
            return SourceCancellationResult(skipped_by_reason=skips["skipped_by_reason"])

    @activity.defn(name="harborrag.pause_source_ingestion")
    async def pause_source_ingestion(self, request: SourcePauseInput) -> None:
        """Pause the source ingestion."""
        with self._observability.boundary("PauseSourceIngestion"):
            await self._runtime.sources.pause(request.task_id)

    @activity.defn(name="harborrag.resume_source_ingestion")
    async def resume_source_ingestion(self, request: SourceResumeInput) -> None:
        """Resume the source ingestion."""
        with self._observability.boundary("ResumeSourceIngestion"):
            await self._runtime.sources.resume(request.task_id)

    @activity.defn(name="harborrag.record_source_failure")
    async def record_source_failure(self, request: SourceFailureInput) -> None:
        """Record the source ingestion failure."""
        with self._observability.boundary("RecordSourceFailure"):
            await self._runtime.sources.fail(
                request.task_id,
                error_code=request.error_code,
                detail=request.detail,
            )

    @activity.defn(name="harborrag.finalize_source_ingestion")
    async def finalize_source_ingestion(
        self,
        request: SourceFinalizationInput,
    ) -> SourceIngestionResult:
        """Finalize the source ingestion.

        Relation repair and removal reconciliation scale with the source, so a large one runs well
        past any single fixed budget. The heartbeat is what tells a slow finalization from a dead
        worker. It carries repair progress, so a retry resumes where this one stopped.
        """
        with (
            _source_log_context(request.source),
            self._observability.boundary("FinalizeSourceIngestion"),
        ):
            source = to_source_request(request.source)
            planned = await self._runtime.source_plans.documents(
                to_artifact_reference(request.plan_reference),
                context=StorageOperationContext.system(request.source.tenant_id),
            )
            progress = RelationRepairProgress.resume(last_heartbeat_detail())
            outcome = await heartbeat_while(
                self._runtime.sources.finish(
                    source,
                    scan_id=request.scan_id,
                    planned=planned,
                    summary=SourceDispatchSummary(
                        published=request.summary.published,
                        unchanged=request.summary.unchanged,
                        failed=request.summary.failed,
                    ),
                    repair_progress=progress,
                ),
                detail=progress,
            )
            log_event(
                logger,
                "ingestion.source_finalized",
                status=outcome.status.value,
                task_id=outcome.task_id,
                discovered_count=outcome.discovered,
                published_count=outcome.published,
                unchanged_count=outcome.unchanged,
                failed_count=outcome.failed,
                removals_count=len(outcome.removal_candidates),
            )
            return SourceIngestionResult(
                task_id=outcome.task_id,
                scan_id=outcome.scan_id,
                discovered=outcome.discovered,
                published=outcome.published,
                unchanged=outcome.unchanged,
                failed=outcome.failed,
                removal_candidates=reported_removal_candidates(outcome.removal_candidates),
                removal_count=len(outcome.removal_candidates),
                unresolved_relations=outcome.unresolved_relations,
                status=outcome.status.value,
                skipped=outcome.skipped,
                skipped_by_reason=outcome.skipped_by_reason,
            )


def _source_log_context(source: SourceIngestionInput) -> AbstractContextManager[None]:
    """Bind the source's tenant, scope and connector type to every event of the activity."""
    return log_context(
        tenant_id=source.tenant_id,
        source_scope_id=source.source_scope_id,
        connector_type=source.connector_type,
    )
