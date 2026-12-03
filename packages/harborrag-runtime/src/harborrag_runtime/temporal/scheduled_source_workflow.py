"""Temporal workflow that runs a scheduled source ingestion.

Split out of ``source_workflow`` to keep that module within the file-length gate. The
scheduled wrapper runs the source workflow as a child, so it is the only other caller of
the shared helpers it needs.
"""

import asyncio
import hashlib
from datetime import timedelta
from typing import cast

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import (
    is_cancelled_exception,
)
from temporalio.workflow import ParentClosePolicy

from harborrag_core.ingestion.run_contracts import RunKind

from .schemas import (
    ScheduledRunMetricInput,
    ScheduledSourceIngestionInput,
    ScheduledSourceIngestionResult,
    ScheduledSourcePreparation,
    ScheduledSourcePreparationInput,
    SourceIngestionResult,
)


@workflow.defn(name="harborrag.scheduled_source_ingestion")
class ScheduledSourceIngestionWorkflow:
    """Workflow that prepares and runs one scheduled source ingestion."""

    @workflow.run
    async def run(
        self,
        request: ScheduledSourceIngestionInput,
    ) -> ScheduledSourceIngestionResult:
        """Run the scheduled ingestion.

        Backfills reuse a past firing's workflow ID; the run ID keeps each execution its own task
        and scan instead of replaying the old plan.

        Another ingestion holds the scope; its scan covers this firing. Warn: repeated skips mean a
        long-running or stranded scan.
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
        workflow.logger.info(
            "Scheduled ingestion started schedule_id=%s workflow_id=%s run_id=%s",
            request.schedule_id,
            info.workflow_id,
            info.run_id,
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
                workflow.logger.warning(
                    "Scheduled ingestion skipped; source scope busy schedule_id=%s "
                    "workflow_id=%s source_scope_id=%s",
                    request.schedule_id,
                    info.workflow_id,
                    preparation.source_scope_id,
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
            workflow.logger.info(
                "Scheduled ingestion child started schedule_id=%s workflow_id=%s "
                "run_id=%s child_workflow_id=%s",
                request.schedule_id,
                info.workflow_id,
                info.run_id,
                handle.id,
            )
            result = cast(SourceIngestionResult, await handle)
        except (Exception, asyncio.CancelledError) as error:
            outcome = "cancelled" if is_cancelled_exception(error) else "failed"
            workflow.logger.error(
                "Scheduled ingestion %s schedule_id=%s workflow_id=%s run_id=%s error_type=%s",
                outcome,
                request.schedule_id,
                info.workflow_id,
                info.run_id,
                type(error).__name__,
            )
            await _record_scheduled_run_metric(request.schedule_id, outcome)
            raise
        outcome = _RESULT_OUTCOMES.get(result.status, "failed")
        workflow.logger.info(
            "Scheduled ingestion finished outcome=%s schedule_id=%s workflow_id=%s run_id=%s",
            outcome,
            request.schedule_id,
            info.workflow_id,
            info.run_id,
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
"""Termination and execution timeouts end the run without running workflow code, so they are never
recorded here.
"""


async def _record_scheduled_run_metric(
    schedule_id: str,
    outcome: str,
    *,
    schedule_to_start_seconds: float | None = None,
) -> None:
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
        workflow.logger.warning(
            "Scheduled run metric recording failed schedule_id=%s outcome=%s error_type=%s",
            schedule_id,
            outcome,
            type(error).__name__,
        )


def _scheduled_task_id(schedule_id: str, workflow_id: str, run_id: str) -> str:
    digest = hashlib.sha256(f"{schedule_id}:{workflow_id}:{run_id}".encode()).hexdigest()[:32]
    return f"scheduled-{digest}"
