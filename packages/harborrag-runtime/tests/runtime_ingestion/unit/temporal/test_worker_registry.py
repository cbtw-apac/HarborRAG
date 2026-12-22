"""Temporal worker registration inventory and sandbox compatibility."""

from __future__ import annotations

import pytest
from temporalio import workflow

from harborrag_runtime.temporal import worker_registry as registry
from harborrag_runtime.temporal.document_workflow import DocumentIngestionWorkflow
from harborrag_runtime.temporal.reindex_workflow import ReindexWorkflow
from harborrag_runtime.temporal.retry_workflow import (
    DocumentRetryWorkflow,
    RetryFailuresWorkflow,
)
from harborrag_runtime.temporal.scheduled_source_workflow import (
    ScheduledSourceIngestionWorkflow,
    _scheduled_task_id,
)
from harborrag_runtime.temporal.source_batch_workflow import SourceBatchWorkflow
from harborrag_runtime.temporal.source_workflow import SourceIngestionWorkflow

WORKFLOWS = (
    SourceIngestionWorkflow,
    ScheduledSourceIngestionWorkflow,
    SourceBatchWorkflow,
    DocumentIngestionWorkflow,
    DocumentRetryWorkflow,
    RetryFailuresWorkflow,
    ReindexWorkflow,
)


def test_scheduled_ingestion_task_ids_are_unique_per_firing() -> None:
    first = _scheduled_task_id("schedule-source-1", "harborrag-scheduled:2026-09-28T00:00Z", "r1")
    second = _scheduled_task_id("schedule-source-1", "harborrag-scheduled:2026-09-29T00:00Z", "r2")

    assert first != second
    assert len(first) <= 128


def test_backfilled_firing_of_a_past_time_gets_a_new_task_id() -> None:
    workflow_id = "harborrag-scheduled:2026-09-28T00:00Z"

    original = _scheduled_task_id("schedule-source-1", workflow_id, "run-1")
    backfill = _scheduled_task_id("schedule-source-1", workflow_id, "run-2")

    assert original != backfill


@pytest.mark.parametrize("workflow_type", WORKFLOWS)
@pytest.mark.asyncio
async def test_registered_workflows_validate_in_default_temporal_sandbox(
    workflow_type, sandbox_runner
) -> None:
    definition = workflow._Definition.must_from_class(workflow_type)

    sandbox_runner().prepare_workflow(definition)


def test_worker_registration_validation_fails_loudly_for_duplicates() -> None:
    registrations = (
        ("harborrag-discovery", (SourceIngestionWorkflow,), ()),
        ("harborrag-transform", (SourceIngestionWorkflow,), ()),
        ("harborrag-io", (), ()),
        ("harborrag-parser", (), ()),
        ("harborrag-model", (), ()),
        ("harborrag-index", (), ()),
    )

    with pytest.raises(RuntimeError, match="duplicate_workflows"):
        registry.validate_worker_registrations(registrations)


def test_worker_registration_inventory_is_complete() -> None:
    activities = object.__new__(registry.IngestionActivities)
    maintenance = object.__new__(registry.MaintenanceActivities)
    registrations = registry.worker_registrations(activities, maintenance)

    workflow_names = {
        workflow_type.__name__ for _, workflows, _ in registrations for workflow_type in workflows
    }
    activity_names = {
        activity_fn.__name__
        for _, _, activity_functions in registrations
        for activity_fn in activity_functions
    }

    assert workflow_names == {workflow_type.__name__ for workflow_type in WORKFLOWS}
    assert activity_names == {
        "build_projections",
        "build_relations",
        "cancel_source_ingestion",
        "chunk_and_validate",
        "cleanup_reindex_projections",
        "cleanup_source_projections",
        "close_cancelled_source_execution",
        "discover_source_items",
        "encode_chunks",
        "fetch_and_capture_raw",
        "finalize_retry_failures",
        "finalize_source_ingestion",
        "parse_and_normalize",
        "pause_batch_execution",
        "pause_source_ingestion",
        "pause_workflow_execution",
        "persist_canonical",
        "prepare_retry_failures",
        "prepare_scheduled_source",
        "publish_version",
        "read_cancelled_source_result",
        "record_document_failure",
        "record_retry_document_failure",
        "record_retry_failures_task_failure",
        "record_source_failure",
        "record_scheduled_run_metrics",
        "reindex",
        "repair_reindex_relations",
        "retry_document_release",
        "sync_content_units",
        "unpause_workflow_execution",
        "verify_projections",
        "write_graph_projection",
        "write_vector_projection",
        "resume_source_ingestion",
    }
