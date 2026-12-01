"""Temporal workflows that run a source ingestion.

Workflow code stays deterministic: a change to the activities, children, timers or signals
a run takes goes behind a ``workflow.patched`` marker, so recorded histories still replay.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import (
    ActivityError,
    ChildWorkflowError,
    FailureError,
    is_cancelled_exception,
)
from temporalio.workflow import ActivityCancellationType, ParentClosePolicy

from harborrag_core.ingestion.run_contracts import RunKind
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_engine.ingestion.source.tasks import source_scan_id
from harborrag_runtime.temporal.failure_handling import durable_failure

from .maintenance_schemas import ProjectionCleanupResult
from .policies import (
    temporal_retry_policy,
)
from .schemas import (
    DocumentDispatchSummary,
    ScheduledRunMetricInput,
    ScheduledSourceIngestionInput,
    ScheduledSourceIngestionResult,
    ScheduledSourcePreparation,
    ScheduledSourcePreparationInput,
    SourceBatchInput,
    SourceCancellationInput,
    SourceCancellationResult,
    SourceContinuation,
    SourceDiscoveryResult,
    SourceFailureInput,
    SourceFinalizationInput,
    SourceIngestionInput,
    SourceIngestionResult,
    SourceIngestionStatus,
    SourcePauseInput,
    SourceResumeInput,
    WorkflowExecutionControlInput,
)

_DISCOVER_FAILURE_STATUS_PATCH = "discover-failure-status"
_RUN_FAILURE_STATUS_PATCH = "run-failure-status"
_PAUSE_PERSISTENCE_PATCH = "harborrag-source-pause-persistence"
_PAUSE_RELAY_TEARDOWN_PATCH = "harborrag-source-pause-relay-teardown"
_SIGNAL_ONLY_BATCH_PAUSE_PATCH = "harborrag-source-signal-only-batch-pause"
_RECORDS_CANCELLATION_PATCH = "harborrag-source-records-cancellation"
_GUARDED_DISCOVERY_STOP_PATCH = "harborrag-source-guarded-discovery-stop"
_CANCEL_CLOSED_BATCH_PATCH = "harborrag-source-cancel-closed-batch"
_PROMPT_DISCOVERY_CANCEL_PATCH = "harborrag-source-prompt-discovery-cancel"
_INGESTION_STATUS_MEMO_PATCH = "harborrag-source-ingestion-status-memo"
_INGESTION_STATUS_MEMO = "HarborRAGIngestionStatus"
_NATIVE_GRACEFUL_CANCEL_PATCH = "harborrag-source-native-graceful-cancel"
_SCHEDULED_CHILD_CANCEL_PATCH = "harborrag-scheduled-child-cancel"
_NATIVE_PAUSE_QUEUE_TIMEOUT_PATCH = "harborrag-native-pause-queue-timeout"
_NATIVE_BATCH_PAUSE_PATCH = "harborrag-native-batch-pause"
_NATIVE_UNPAUSE_RESUMES_SOURCE_PATCH = "harborrag-native-unpause-resumes-source"


@workflow.defn(name="harborrag.scheduled_source_ingestion")
class ScheduledSourceIngestionWorkflow:
    """Workflow that prepares and runs one scheduled source ingestion."""

    @workflow.run
    async def run(
        self,
        request: ScheduledSourceIngestionInput,
    ) -> ScheduledSourceIngestionResult:
        """Prepare the scheduled source run and run it as a child workflow.

        Backfills reuse a past firing's workflow ID, so the task ID also derives from the run
        ID. Each execution then gets its own task and scan instead of replaying the old plan.
        A firing whose source scope another ingestion holds is skipped, because that scan
        covers it.
        """
        info = workflow.info()
        scheduled_at = info.typed_search_attributes.get(
            SearchAttributeKey.for_datetime("TemporalScheduledStartTime")
        )
        schedule_to_start_seconds = (
            max(0.0, (info.workflow_start_time - scheduled_at).total_seconds())
            if scheduled_at is not None
            else None
        )
        log_event(
            workflow.logger,
            "temporal.scheduled_run_started",
            schedule_id=request.schedule_id,
            workflow_id=info.workflow_id,
            run_id=info.run_id,
        )
        await _record_scheduled_run_metric(
            request.schedule_id,
            "started",
            schedule_to_start_seconds=schedule_to_start_seconds,
        )
        task_id = _scheduled_task_id(request.schedule_id, info.workflow_id, info.run_id)
        try:
            preparation = await workflow.execute_activity(
                "harborrag.prepare_scheduled_source",
                ScheduledSourcePreparationInput(
                    task_id=task_id,
                    tenant_id=request.tenant_id,
                    connection_id=request.connection_id,
                    source_scope_id=request.source_scope_id,
                    force_reprocess=request.force_reprocess,
                ),
                result_type=ScheduledSourcePreparation,
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if preparation.source is None:
                log_event(
                    workflow.logger,
                    "temporal.scheduled_run_skipped",
                    level=logging.WARNING,
                    hint="Repeated skips mean a long-running or stranded scan holds the scope.",
                    reason="source_scope_busy",
                    schedule_id=request.schedule_id,
                    workflow_id=info.workflow_id,
                    source_scope_id=preparation.source_scope_id,
                )
                await _record_scheduled_run_metric(request.schedule_id, "skipped")
                return ScheduledSourceIngestionResult(
                    schedule_id=request.schedule_id, outcome="skipped"
                )
            handle = await workflow.start_child_workflow(
                "harborrag.source_ingestion",
                preparation.source,
                id=RunKind.SOURCE.workflow_id(task_id),
                task_queue=preparation.source.workflow_options.task_queues.discovery,
                result_type=SourceIngestionResult,
                parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
            )
            log_event(
                workflow.logger,
                "temporal.scheduled_run_child_started",
                schedule_id=request.schedule_id,
                workflow_id=info.workflow_id,
                run_id=info.run_id,
                child_workflow_id=handle.id,
            )
            result = cast(SourceIngestionResult, await handle)
        except (Exception, asyncio.CancelledError) as error:
            outcome = "cancelled" if is_cancelled_exception(error) else "failed"
            log_failure(
                workflow.logger,
                "temporal.scheduled_run_failed",
                error,
                FailureKind.CLASSIFIED,
                outcome=outcome,
                schedule_id=request.schedule_id,
                workflow_id=info.workflow_id,
                run_id=info.run_id,
            )
            await _record_scheduled_run_metric(request.schedule_id, outcome)
            if (
                isinstance(error, ChildWorkflowError)
                and outcome == "cancelled"
                and workflow.cancellation_reason() is None
                and workflow.patched(_SCHEDULED_CHILD_CANCEL_PATCH)
            ):
                cancelled_result = await workflow.execute_activity(
                    "harborrag.read_cancelled_source_result",
                    SourceCancellationInput(task_id=task_id),
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    result_type=cast(type, SourceIngestionResult | None),
                )
                if cancelled_result is not None:
                    return ScheduledSourceIngestionResult(
                        schedule_id=request.schedule_id,
                        outcome=outcome,
                        task_id=task_id,
                        result=cancelled_result,
                    )
            raise
        outcome = _RESULT_OUTCOMES.get(result.status, "failed")
        log_event(
            workflow.logger,
            "temporal.scheduled_run_finished",
            outcome=outcome,
            schedule_id=request.schedule_id,
            workflow_id=info.workflow_id,
            run_id=info.run_id,
        )
        await _record_scheduled_run_metric(request.schedule_id, outcome)
        return ScheduledSourceIngestionResult(
            schedule_id=request.schedule_id,
            outcome=outcome,
            task_id=task_id,
            result=result,
        )


_RESULT_OUTCOMES = {
    "COMPLETED": "completed",
    "PARTIAL": "partial",
    "CANCELLED": "cancelled",
    "FAILED": "failed",
}
"""Scheduled-run outcome of each source run status.

Termination and execution timeouts end the run without running workflow code, so they are
never recorded here.
"""


async def _record_scheduled_run_metric(
    schedule_id: str,
    outcome: str,
    *,
    schedule_to_start_seconds: float | None = None,
) -> None:
    """Record a scheduled run's outcome metric without ever failing the run."""
    try:
        await workflow.execute_activity(
            "harborrag.record_scheduled_run_metrics",
            ScheduledRunMetricInput(
                schedule_id=schedule_id,
                outcome=outcome,
                schedule_to_start_seconds=schedule_to_start_seconds,
            ),
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
    except Exception as error:
        log_failure(
            workflow.logger,
            "temporal.scheduled_run_metric_failed",
            error,
            FailureKind.EXPECTED,
            schedule_id=schedule_id,
            outcome=outcome,
        )


def _publish_ingestion_status(status: str | None) -> None:
    """Expose cooperative pause and cancellation in Temporal's workflow details."""
    if (
        workflow.in_workflow()
        and workflow.memo_value(_INGESTION_STATUS_MEMO, None) != status
        and workflow.patched(_INGESTION_STATUS_MEMO_PATCH)
    ):
        workflow.upsert_memo({_INGESTION_STATUS_MEMO: status})


def _scheduled_task_id(schedule_id: str, workflow_id: str, run_id: str) -> str:
    """Derive the task ID of one scheduled execution from its schedule, workflow and run."""
    digest = hashlib.sha256(f"{schedule_id}:{workflow_id}:{run_id}".encode()).hexdigest()[:32]
    return f"scheduled-{digest}"


def _prompt_discovery_cancel() -> bool:
    """Whether a graceful cancel stops discovery instead of waiting for it to end.

    Runs recorded before the patch wait for it. Outside a workflow they wait too, since
    cancelling the activity needs the workflow event loop.
    """
    return workflow.in_workflow() and workflow.patched(_PROMPT_DISCOVERY_CANCEL_PATCH)


def _current_details(status: str, task_id: str) -> str:
    """Describe a paused or cancelling run for the Temporal UI, with IDs and states only."""
    since = workflow.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    if status == "PAUSED":
        return (
            f"Paused by HarborRAG at {since}; "
            f"resume with POST /v1/admin/ingestions/{task_id}/resume"
        )
    if status == "CANCELLING":
        return f"Cancelling at HarborRAG's request since {since}"
    return ""


@workflow.defn(name="harborrag.source_ingestion")
class SourceIngestionWorkflow:
    """Workflow that discovers a source's documents and ingests them in batches."""

    def __init__(self) -> None:
        self._summary = DocumentDispatchSummary()
        self._discovered = 0
        self._skipped_by_reason: dict[str, int] = {}
        self._batch_number = 0
        self._task_id = "pending"
        self._status = "PENDING"
        self._paused = False
        self._pause_generation = 0
        self._pause_persisted = False
        self._pause_relay_applied = False
        self._native_pause_pending = False
        self._relay_busy = False
        self._relay_stopping = False
        self._cancel_requested = False
        self._graceful_cancel_result: SourceIngestionResult | None = None

    @workflow.run
    async def run(
        self,
        request: SourceIngestionInput,
    ) -> SourceIngestionResult:
        """Run the source ingestion.

        A pause that arrives during discovery is handled once discovery ends. A graceful
        cancel stops discovery and ends the run cancelled. In runs recorded before that
        patch, the cancel also waits for discovery to end. Either is handled inside the
        run's failure and cancellation recording.
        """
        self._task_id = request.task_id
        self._set_status("RUNNING")
        discovery, start_index = await self._initial_state(request)
        self._count_discovery(discovery)
        guarded_stop = not workflow.in_workflow() or workflow.patched(_GUARDED_DISCOVERY_STOP_PATCH)
        if not guarded_stop and await self._stop_requested(request):
            return await self._cancelled_result(request, discovery)
        completed_in_run = 0
        try:
            if discovery is None or (guarded_stop and await self._stop_requested(request)):
                return await self._cancelled_result(request, discovery)
            for start in range(
                start_index,
                discovery.document_count,
                request.batch_size,
            ):
                if await self._stop_requested(request):
                    return await self._cancelled_result(request, discovery)
                end = min(discovery.document_count, start + request.batch_size)
                batch_result, cancelled_during_batch = await self._run_batch(
                    request,
                    discovery,
                    start,
                    end,
                )
                self._summary = self._summary.merge(batch_result)
                if cancelled_during_batch:
                    return await self._cancelled_result(request, discovery)
                self._batch_number += 1
                completed_in_run += 1
                if await self._stop_requested(request):
                    return await self._cancelled_result(request, discovery)
                self._continue_as_new_if_due(request, discovery, end, completed_in_run)
            if await self._stop_requested(request):
                return await self._cancelled_result(request, discovery)
            result = await workflow.execute_activity(
                "harborrag.finalize_source_ingestion",
                SourceFinalizationInput(
                    source=request,
                    scan_id=discovery.scan_id,
                    plan_reference=discovery.plan_reference,
                    summary=self._summary,
                ),
                task_queue=request.workflow_options.task_queues.discovery,
                start_to_close_timeout=timedelta(
                    seconds=request.workflow_options.timeouts.finalization_seconds
                ),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
                result_type=SourceIngestionResult,
            )
        except asyncio.CancelledError:
            await self._record_hard_cancellation(request)
            raise
        except (ActivityError, ChildWorkflowError) as error:
            await self._record_failed_step(request, error)
            raise
        self._set_status(result.status)
        await self._cleanup_source(request)
        return cast(SourceIngestionResult, result)

    def _set_status(self, status: str) -> None:
        """Set the run's status and the details the Temporal UI shows for it.

        A paused run is paused by signal, so Temporal shows it as running. The details say it
        is paused, since when, and how to resume it. A status set again keeps its details.
        """
        if status == self._status:
            return
        self._status = status
        if workflow.in_workflow():
            workflow.set_current_details(_current_details(status, self._task_id))

    def _count_discovery(self, discovery: SourceDiscoveryResult | None) -> None:
        """Report the documents and skips of a discovery that finished."""
        if discovery is not None:
            self._discovered = discovery.document_count
            self._skipped_by_reason = dict(discovery.skipped_by_reason)

    async def _record_failed_step(
        self,
        request: SourceIngestionInput,
        error: ActivityError | ChildWorkflowError,
    ) -> None:
        """Record a failed batch or finalization as the run's cancellation or failure."""
        if is_cancelled_exception(error) and workflow.patched(_RECORDS_CANCELLATION_PATCH):
            await self._record_hard_cancellation(request)
            return
        await self._record_run_failure(request, error)

    def _continue_as_new_if_due(
        self,
        request: SourceIngestionInput,
        discovery: SourceDiscoveryResult,
        end: int,
        completed_in_run: int,
    ) -> None:
        """Continue as a new run from ``end`` once this run's batch budget is spent.

        The budget is spent after ``continue_after_batches`` batches, or earlier when
        Temporal suggests it. A run whose last batch ended at ``end`` goes on to
        finalize instead.
        """
        if end < discovery.document_count and (
            completed_in_run >= request.continue_after_batches
            or workflow.info().is_continue_as_new_suggested()
        ):
            workflow.continue_as_new(
                replace(
                    request,
                    continuation=SourceContinuation(
                        scan_id=discovery.scan_id,
                        plan_reference=discovery.plan_reference,
                        document_count=discovery.document_count,
                        next_document_index=end,
                        batch_number=self._batch_number,
                        summary=self._summary,
                        skipped_by_reason=self._skipped_by_reason,
                    ),
                )
            )

    async def _record_run_failure(
        self,
        request: SourceIngestionInput,
        error: ActivityError | ChildWorkflowError,
    ) -> None:
        """Persist a hard batch or finalization failure before it closes the run.

        A child batch, or finalization itself, can exhaust its retries and fail hard.
        Recording it moves the control-plane task row off RUNNING, and the closed
        workflow's ``get_status`` says FAILED, as after a failed discovery.
        """
        if workflow.patched(_RUN_FAILURE_STATUS_PATCH):
            self._set_status("FAILED")
        _publish_ingestion_status(None)
        error_code, _ = durable_failure(error)
        await workflow.execute_activity(
            "harborrag.record_source_failure",
            SourceFailureInput(
                task_id=request.task_id,
                error_code=error_code,
            ),
            task_queue=request.workflow_options.task_queues.discovery,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
        )

    async def _initial_state(
        self, request: SourceIngestionInput
    ) -> tuple[SourceDiscoveryResult | None, int]:
        """Return the run's discovery, or None when a graceful cancel stopped it, and its start."""
        continuation = request.continuation
        if continuation is not None:
            self._summary = continuation.summary
            self._batch_number = continuation.batch_number
            return (
                SourceDiscoveryResult(
                    scan_id=continuation.scan_id,
                    plan_reference=continuation.plan_reference,
                    document_count=continuation.document_count,
                    skipped_by_reason=continuation.skipped_by_reason,
                ),
                continuation.next_document_index,
            )
        try:
            return await self._discover(request), 0
        except asyncio.CancelledError:
            await self._record_hard_cancellation(request)
            raise

    async def _run_batch(
        self,
        request: SourceIngestionInput,
        discovery: SourceDiscoveryResult,
        start: int,
        end: int,
    ) -> tuple[DocumentDispatchSummary, bool]:
        handle = await workflow.start_child_workflow(
            "harborrag.source_batch",
            SourceBatchInput(
                task_id=request.task_id,
                tenant_id=request.tenant_id,
                connector_name=request.connector_name,
                plan_reference=discovery.plan_reference,
                start_index=start,
                end_index=end,
                batch_number=self._batch_number,
                document_concurrency=request.document_concurrency,
                workflow_options=request.workflow_options,
            ),
            id=(f"harborrag-source-batch:{request.task_id}:{self._batch_number}"),
            task_queue=request.workflow_options.task_queues.transform,
            result_type=DocumentDispatchSummary,
            parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
        )
        batch_future = asyncio.ensure_future(handle)
        cancel_future = asyncio.create_task(workflow.wait_condition(lambda: self._cancel_requested))
        self._relay_busy = False
        self._relay_stopping = False
        pause_relay = asyncio.create_task(self._relay_pause_signals(handle, request))
        try:
            done, _ = await workflow.wait(
                {batch_future, cancel_future}, return_when=asyncio.FIRST_COMPLETED
            )
            if batch_future in done:
                cancel_future.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cancel_future
                return cast(DocumentDispatchSummary, await batch_future), False
            await self._cancel_batch(handle)
            return cast(DocumentDispatchSummary, await batch_future), True
        finally:
            await self._stop_pause_relay(pause_relay)

    @staticmethod
    async def _cancel_batch(
        handle: workflow.ChildWorkflowHandle[Any, DocumentDispatchSummary],
    ) -> None:
        """Ask the batch child to stop gracefully.

        A batch that closed before this workflow saw it finish rejects the signal.
        Its result still stands, and the run is cancelled with it.
        """
        try:
            await handle.signal("request_graceful_cancel")
        except FailureError as error:
            if is_cancelled_exception(error) or not workflow.patched(_CANCEL_CLOSED_BATCH_PATCH):
                raise
            log_event(
                workflow.logger,
                "temporal.batch_cancel_skipped",
                reason="batch_closed",
                batch_workflow_id=handle.id,
            )

    async def _stop_pause_relay(self, pause_relay: asyncio.Task[None]) -> None:
        """End the batch's pause relay without failing the run.

        A busy relay finishes its step, skipping the closed child, and returns. Its
        activity or signal is never cancelled mid-step, so a successful batch is not
        recorded FAILED and no cancelled activity commits after a later resume. An idle
        relay has nothing in flight and is cancelled.
        """
        if self._relay_busy and workflow.patched(_PAUSE_RELAY_TEARDOWN_PATCH):
            self._relay_stopping = True
        else:
            pause_relay.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pause_relay

    async def _relay_pause_signals(
        self,
        handle: workflow.ChildWorkflowHandle[Any, DocumentDispatchSummary],
        request: SourceIngestionInput,
    ) -> None:
        """Forward this workflow's pause and resume signals to the active batch child.

        The child cannot see the parent's ``_paused`` state, so a pause requested while
        a batch dispatches its document waves is enforced through this relay. The relay
        returns when it is woken only to stop, because the batch closed with nothing
        left to relay.
        """
        relayed = False
        while True:

            def _relay_wakes(current: bool = relayed) -> bool:
                return self._paused != current or self._relay_stopping

            await workflow.wait_condition(_relay_wakes)
            if self._paused == relayed:
                return
            relayed = self._paused
            self._relay_busy = True
            await self._relay_step(handle, request, paused=relayed)
            self._relay_busy = False

    async def _relay_step(
        self,
        handle: workflow.ChildWorkflowHandle[Any, DocumentDispatchSummary],
        request: SourceIngestionInput,
        *,
        paused: bool,
    ) -> None:
        """Persist one pause or resume and relay it to the batch child.

        The state is persisted even while the relay stops, so the task row matches
        ``_paused``. A stopped relay leaves the child to the batch boundary's own pause.
        """
        if not workflow.patched(_PAUSE_PERSISTENCE_PATCH):
            await self._signal_batch(handle, "pause" if paused else "resume")
            return
        self._native_pause_pending = paused and request.workflow_options.native_pause
        await workflow.execute_activity(
            "harborrag.pause_source_ingestion" if paused else "harborrag.resume_source_ingestion",
            SourcePauseInput(task_id=self._task_id)
            if paused
            else SourceResumeInput(task_id=self._task_id),
            task_queue=request.workflow_options.task_queues.discovery,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
        )
        _publish_ingestion_status("paused" if paused else None)
        if paused:
            await self._signal_batch(handle, "pause")
            if not workflow.patched(_SIGNAL_ONLY_BATCH_PAUSE_PATCH):
                await self._control_batch(handle, request, "harborrag.pause_workflow_execution")
            await self._apply_native_batch_pause(handle, request)
            await self._apply_native_pause(request)
            if self._paused and not self._relay_stopping:
                self._pause_relay_applied = True
        else:
            await self._control_batch(handle, request, "harborrag.unpause_workflow_execution")
            await self._signal_batch(handle, "resume")
            self._pause_relay_applied = False

    async def _signal_batch(
        self,
        handle: workflow.ChildWorkflowHandle[Any, DocumentDispatchSummary],
        name: str,
    ) -> None:
        """Send a signal to the batch child workflow.

        Only a closed child rejects a signal. It closed before this workflow saw it finish, and
        there is nothing left to pause or resume.
        """
        if self._relay_stopping:
            return
        try:
            await handle.signal(name)
        except FailureError as error:
            if is_cancelled_exception(error) or not workflow.patched(_PAUSE_RELAY_TEARDOWN_PATCH):
                raise
            log_event(
                workflow.logger,
                "temporal.pause_relay_signal_skipped",
                reason="batch_closed",
                signal_type=name,
                batch_workflow_id=handle.id,
            )

    async def _control_batch(
        self,
        handle: workflow.ChildWorkflowHandle[Any, DocumentDispatchSummary],
        request: SourceIngestionInput,
        activity_name: str,
    ) -> None:
        if self._relay_stopping:
            return
        await workflow.execute_activity(
            activity_name,
            WorkflowExecutionControlInput(workflow_id=handle.id),
            task_queue=request.workflow_options.task_queues.discovery,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
        )

    async def _apply_native_batch_pause(
        self,
        handle: workflow.ChildWorkflowHandle[Any, DocumentDispatchSummary],
        request: SourceIngestionInput,
    ) -> None:
        """Natively pause the signal-paused batch before the root, so both read ``Paused``.

        The relay's resume branch unpauses the batch again, and a graceful cancel goes
        through that branch too, so the batch is never left natively paused.
        """
        if (
            self._relay_stopping
            or not (self._native_pause_pending and self._paused)
            or not workflow.patched(_NATIVE_BATCH_PAUSE_PATCH)
        ):
            return
        try:
            await workflow.execute_activity(
                "harborrag.pause_batch_execution",
                WorkflowExecutionControlInput(workflow_id=handle.id),
                task_queue=request.workflow_options.task_queues.discovery,
                start_to_close_timeout=timedelta(seconds=5),
                schedule_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            workflow.logger.warning(
                "Native batch pause failed; cooperative pause remains applied task_id=%s",
                request.task_id,
            )

    async def _apply_native_pause(self, request: SourceIngestionInput) -> None:
        """Pause the root execution after its own state and the active batch are paused."""
        try:
            if self._native_pause_pending and self._paused:
                info = workflow.info()
                pause_generation = self._pause_generation
                applied = await workflow.execute_activity(
                    "harborrag.pause_workflow_execution",
                    WorkflowExecutionControlInput(workflow_id=info.workflow_id, run_id=info.run_id),
                    task_queue=request.workflow_options.task_queues.discovery,
                    start_to_close_timeout=timedelta(seconds=5),
                    schedule_to_close_timeout=(
                        timedelta(seconds=10)
                        if workflow.patched(_NATIVE_PAUSE_QUEUE_TIMEOUT_PATCH)
                        else None
                    ),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                # A natively paused root cannot process this activity's result until
                # Temporal unpauses it. Older workers returned None even for a skipped
                # pause. Only a confirmed pause can release the matching ingestion pause.
                if (
                    applied is True
                    and self._paused
                    and self._pause_generation == pause_generation
                    and workflow.patched(_NATIVE_UNPAUSE_RESUMES_SOURCE_PATCH)
                ):
                    self.resume()
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            workflow.logger.warning(
                "Native pause failed; cooperative pause remains applied task_id=%s",
                request.task_id,
            )
        finally:
            self._native_pause_pending = False

    async def _record_hard_cancellation(self, request: SourceIngestionInput) -> None:
        if self._graceful_cancel_result is not None:
            return
        _publish_ingestion_status(None)
        cleanup = workflow.execute_activity(
            "harborrag.cancel_source_ingestion",
            SourceCancellationInput(task_id=request.task_id),
            task_queue=request.workflow_options.task_queues.discovery,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
        )
        await asyncio.shield(cleanup)

    async def _discover(
        self,
        request: SourceIngestionInput,
    ) -> SourceDiscoveryResult | None:
        """Run source discovery as an activity.

        Each retry resumes from the last persisted page, so the retry bound covers one attempt, not
        the discovery.

        Returns:
            The discovery, or None when a graceful cancel stopped it.
        """
        try:
            if _prompt_discovery_cancel():
                return await self._discover_until_cancelled(request)
            return cast(
                SourceDiscoveryResult,
                await workflow.execute_activity(
                    "harborrag.discover_source_items",
                    request,
                    task_queue=request.workflow_options.task_queues.discovery,
                    start_to_close_timeout=timedelta(
                        seconds=request.workflow_options.timeouts.discovery_seconds
                    ),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
                    result_type=SourceDiscoveryResult,
                ),
            )
        except ActivityError as error:
            if is_cancelled_exception(error) and workflow.patched(_RECORDS_CANCELLATION_PATCH):
                await self._record_hard_cancellation(request)
                raise
            if workflow.patched(_DISCOVER_FAILURE_STATUS_PATCH):
                self._set_status("FAILED")
            error_code, _ = durable_failure(error)
            await workflow.execute_activity(
                "harborrag.record_source_failure",
                SourceFailureInput(
                    task_id=request.task_id,
                    error_code=error_code,
                ),
                task_queue=request.workflow_options.task_queues.discovery,
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
            )
            raise

    async def _discover_until_cancelled(
        self,
        request: SourceIngestionInput,
    ) -> SourceDiscoveryResult | None:
        """Run discovery, and cancel it when a graceful cancel is requested first.

        The cancel reaches the discovery attempt at its next heartbeat. The workflow waits for
        the attempt to stop, so no walk of the source outlives the run.

        Returns:
            The discovery, or None when the cancel stopped it.
        """
        discovery = workflow.start_activity(
            "harborrag.discover_source_items",
            request,
            task_queue=request.workflow_options.task_queues.discovery,
            start_to_close_timeout=timedelta(
                seconds=request.workflow_options.timeouts.discovery_seconds
            ),
            heartbeat_timeout=timedelta(minutes=2),
            retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
            result_type=SourceDiscoveryResult,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )
        await self._cancel_on_request(discovery)
        try:
            return cast(SourceDiscoveryResult, discovery.result())
        except ActivityError as error:
            if not (self._cancel_requested and is_cancelled_exception(error)):
                raise
        return None

    async def _cancel_on_request(self, discovery: workflow.ActivityHandle[Any]) -> None:
        """Wait for discovery to end, cancelling it once a graceful cancel is requested.

        A Temporal cancel of the run also cancels discovery, without waiting for it.
        """
        cancel = asyncio.ensure_future(workflow.wait_condition(lambda: self._cancel_requested))
        waiting: list[asyncio.Future[Any]] = [discovery, cancel]
        try:
            await workflow.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            discovery.cancel()
            raise
        finally:
            if not cancel.done():
                cancel.cancel()
        if not discovery.done():
            discovery.cancel()
            await workflow.wait([discovery])

    @staticmethod
    async def _cleanup_source(request: SourceIngestionInput) -> None:
        try:
            await workflow.execute_activity(
                "harborrag.cleanup_source_projections",
                request,
                task_queue=request.workflow_options.task_queues.index,
                start_to_close_timeout=timedelta(minutes=30),
                retry_policy=temporal_retry_policy(request.workflow_options.retries.document),
                result_type=ProjectionCleanupResult,
            )
        except ActivityError as error:
            log_failure(
                workflow.logger,
                "temporal.source_cleanup_deferred",
                error,
                FailureKind.EXPECTED,
                task_id=request.task_id,
                source_scope_id=request.source_scope_id,
            )

    async def _stop_requested(self, request: SourceIngestionInput) -> bool:
        """Wait out a pause, persisting it, and return whether a cancel was requested."""
        if self._paused and not self._cancel_requested:
            self._set_status("PAUSED")
            persist_pause = workflow.patched(_PAUSE_PERSISTENCE_PATCH)
            if persist_pause and not self._pause_persisted:
                self._native_pause_pending = request.workflow_options.native_pause
                await workflow.execute_activity(
                    "harborrag.pause_source_ingestion",
                    SourcePauseInput(task_id=self._task_id),
                    task_queue=request.workflow_options.task_queues.discovery,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
                )
                _publish_ingestion_status("paused")
                self._pause_persisted = True
                await self._apply_native_pause(request)
                self._pause_relay_applied = True
            await workflow.wait_condition(lambda: not self._paused or self._cancel_requested)
            self._pause_relay_applied = False
            if persist_pause and not self._cancel_requested:
                await workflow.execute_activity(
                    "harborrag.resume_source_ingestion",
                    SourceResumeInput(task_id=self._task_id),
                    task_queue=request.workflow_options.task_queues.discovery,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
                )
                _publish_ingestion_status(None)
                self._pause_persisted = False
            self._set_status("CANCELLING" if self._cancel_requested else "RUNNING")
        return self._cancel_requested

    async def _cancelled_result(
        self,
        request: SourceIngestionInput,
        discovery: SourceDiscoveryResult | None,
    ) -> SourceIngestionResult:
        """Record the graceful cancel and return the run's counts, with every skip so far.

        A cancel activity from before it returned skips, or its result in an older
        history, leaves the discovery skips in place. A run cancelled during discovery
        has no plan, so it reports no documents, under the scan its discovery opened.
        """
        cancelled: SourceCancellationResult | None = await workflow.execute_activity(
            "harborrag.cancel_source_ingestion",
            SourceCancellationInput(task_id=request.task_id),
            task_queue=request.workflow_options.task_queues.discovery,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=temporal_retry_policy(request.workflow_options.retries.discovery),
            result_type=SourceCancellationResult,
        )
        if cancelled is not None:
            self._skipped_by_reason = dict(cancelled.skipped_by_reason)
        _publish_ingestion_status("cancelled")
        await self._cleanup_source(request)
        self._set_status("CANCELLED")
        result = SourceIngestionResult(
            task_id=request.task_id,
            scan_id=source_scan_id(request.task_id) if discovery is None else discovery.scan_id,
            discovered=self._discovered,
            published=self._summary.published,
            unchanged=self._summary.unchanged,
            failed=self._summary.failed,
            removal_candidates=(),
            unresolved_relations=0,
            status="CANCELLED",
            skipped=sum(self._skipped_by_reason.values()),
            skipped_by_reason=dict(self._skipped_by_reason),
        )
        if workflow.in_workflow() and workflow.patched(_NATIVE_GRACEFUL_CANCEL_PATCH):
            self._graceful_cancel_result = result
            await self._close_as_cancelled(request)
        return result

    @staticmethod
    async def _close_as_cancelled(request: SourceIngestionInput) -> None:
        try:
            await workflow.execute_activity(
                "harborrag.close_cancelled_source_execution",
                task_queue=request.workflow_options.task_queues.discovery,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=3),
                cancellation_type=workflow.ActivityCancellationType.ABANDON,
            )
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            workflow.logger.warning(
                "Temporal could not close a gracefully cancelled source as Canceled task_id=%s",
                request.task_id,
            )
            return
        # The cancellation can be delivered either before or after the activity completes.
        await workflow.wait_condition(lambda: False)

    @workflow.query
    def get_graceful_cancel_result(self) -> SourceIngestionResult | None:
        """Return the summary of a run that drained before receiving native cancellation."""
        return self._graceful_cancel_result

    @workflow.signal
    def pause(self) -> None:
        """Pause dispatch of further documents."""
        if not self._cancel_requested and not self._paused:
            self._paused = True
            self._pause_generation += 1
            self._pause_persisted = False
            self._pause_relay_applied = False
            self._set_status("PAUSED")

    @workflow.signal
    def resume(self) -> None:
        """Resume dispatch of documents."""
        was_paused = self._paused
        self._paused = False
        if was_paused and not self._cancel_requested:
            self._pause_persisted = False
            self._pause_relay_applied = False
            self._set_status("RUNNING")

    @workflow.signal
    def request_graceful_cancel(self) -> None:
        """Stop dispatching, and stop a discovery in progress."""
        self._cancel_requested = True
        self._paused = False
        self._set_status("CANCELLING")

    @workflow.query
    def get_status(self) -> SourceIngestionStatus:
        """Return the workflow's status."""
        return SourceIngestionStatus(
            task_id=self._task_id,
            status=self._status,
            paused=self._paused,
            cancel_requested=self._cancel_requested,
            pause_applied=self._pause_relay_applied,
            native_pause_pending=self._native_pause_pending,
        )

    @workflow.query
    def get_progress(self) -> dict[str, int]:
        """Return document counts so far."""
        return {
            "discovered": self._discovered,
            "published": self._summary.published,
            "unchanged": self._summary.unchanged,
            "failed": self._summary.failed,
            "skipped": sum(self._skipped_by_reason.values()),
            "completed_batches": self._batch_number,
        }
