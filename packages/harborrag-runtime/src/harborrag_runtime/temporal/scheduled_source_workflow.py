"""Temporal workflow that prepares and runs one scheduled source ingestion.

Workflow code stays deterministic: a change to the activities, children, timers or signals
a run takes goes behind a ``workflow.patched`` marker, so recorded histories still replay.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import timedelta
from typing import cast

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import ActivityError, ChildWorkflowError, is_cancelled_exception
from temporalio.workflow import ParentClosePolicy

from harborrag_core.ingestion.run_contracts import RunKind
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure

from .schemas import (
    ScheduledRunMetricInput,
    ScheduledSourceIngestionInput,
    ScheduledSourceIngestionResult,
    ScheduledSourcePreparation,
    ScheduledSourcePreparationInput,
    SourceCancellationInput,
    SourceIngestionResult,
)

_SCHEDULED_CHILD_CANCEL_PATCH = "harborrag-scheduled-child-cancel"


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
            # result_type makes the payload converter return a SourceIngestionResult.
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
                    # The converter accepts an optional type, which the stub types as `type`.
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
    """Record a scheduled run's outcome metric. A failed metric activity never fails the run."""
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
    except ActivityError as error:
        log_failure(
            workflow.logger,
            "temporal.scheduled_run_metric_failed",
            error,
            FailureKind.EXPECTED,
            schedule_id=schedule_id,
            outcome=outcome,
        )


def _scheduled_task_id(schedule_id: str, workflow_id: str, run_id: str) -> str:
    """Derive the task ID of one scheduled execution from its schedule, workflow and run."""
    digest = hashlib.sha256(f"{schedule_id}:{workflow_id}:{run_id}".encode()).hexdigest()[:32]
    return f"scheduled-{digest}"
