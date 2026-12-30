"""Histories recorded before access labels still replay against today's workflows.

Recorded at tree ce2f8c4d44632231b1960db296a43a7292275393, before labels, with stub
activities and synthetic IDs. Never re-record them: a history written after labels reach a
payload proves nothing about runs already in flight.

The scheduled history's workflow ID is ``harborrag-scheduled-source:pre-labels`` rather than
``harborrag-scheduled:pre-labels``, because that workflow derives its child's ID from its own.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError, WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from harborrag_runtime.temporal.document_workflow import DocumentIngestionWorkflow
from harborrag_runtime.temporal.failure_handling import terminal_failure_code
from harborrag_runtime.temporal.maintenance_schemas import ProjectionCleanupResult
from harborrag_runtime.temporal.reindex_workflow import ReindexWorkflow
from harborrag_runtime.temporal.retry_workflow import (
    DocumentRetryWorkflow,
    RetryFailuresWorkflow,
)
from harborrag_runtime.temporal.scheduled_source_workflow import (
    ScheduledSourceIngestionWorkflow,
)
from harborrag_runtime.temporal.schemas import (
    DocumentDispatchSummary,
    SourceFailureInput,
    SourceFinalizationInput,
    SourceIngestionResult,
)
from harborrag_runtime.temporal.source_batch_workflow import SourceBatchWorkflow
from harborrag_runtime.temporal.source_workflow import SourceIngestionWorkflow
from runtime_ingestion.discovery_support import RecordingRun, stored_mapping
from runtime_ingestion.pre_labels_support import recorded_source_input

pytestmark = [pytest.mark.graybox, pytest.mark.acl]

_HISTORIES = Path(__file__).parent / "histories" / "pre_labels"
_WORKFLOW_BY_FILE: dict[str, tuple[type[Any], str]] = {
    "source_completed.json": (SourceIngestionWorkflow, "harborrag-source:pre-labels"),
    "scheduled_completed.json": (
        ScheduledSourceIngestionWorkflow,
        "harborrag-scheduled-source:pre-labels",
    ),
    "batch_completed.json": (SourceBatchWorkflow, "harborrag-source-batch:pre-labels"),
    "document_published.json": (DocumentIngestionWorkflow, "harborrag-document:pre-labels"),
    "retry_completed.json": (RetryFailuresWorkflow, "harborrag-retry:pre-labels"),
    "document_retry_published.json": (
        DocumentRetryWorkflow,
        "harborrag-document-retry:pre-labels",
    ),
    "reindex_completed.json": (ReindexWorkflow, "harborrag-reindex:pre-labels"),
}
_LABELS_KEY = "labels"


def test_every_pre_labels_history_is_listed() -> None:
    """Every recorded history file has a workflow to replay against."""
    assert {path.name for path in _HISTORIES.glob("*.json")} == set(_WORKFLOW_BY_FILE)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_WORKFLOW_BY_FILE))
async def test_pre_labels_history_replays_against_todays_workflows(name: str) -> None:
    """Each recorded history replays without non-determinism."""
    workflow_class, workflow_id = _WORKFLOW_BY_FILE[name]
    history = WorkflowHistory.from_json(workflow_id, (_HISTORIES / name).read_text())

    replayer = Replayer(workflows=[workflow_class], workflow_runner=UnsandboxedWorkflowRunner())
    result = await replayer.replay_workflow(history, raise_on_replay_failure=False)

    assert result.replay_failure is None


@pytest.mark.parametrize("name", sorted(_WORKFLOW_BY_FILE))
def test_every_pre_labels_history_recorded_a_completed_run(name: str) -> None:
    """Each history ends in a completed run, so replaying it covers the whole workflow."""
    last_event = _events(name)[-1]

    assert last_event["eventType"] == EventType.Name(
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED
    )


def test_pre_labels_histories_were_recorded_without_labels() -> None:
    """No request in the recordings carries labels, so they predate them."""
    preparation = _decoded_activity_result("scheduled_completed.json", key="source_scope_id")
    request_carriers = [
        *_request_inputs("source_completed.json"),
        *_request_inputs("scheduled_completed.json"),
        *_request_inputs("batch_completed.json"),
        *_request_inputs("document_published.json"),
        preparation,
    ]

    assert preparation["source"]["task_id"]
    assert all(_LABELS_KEY not in _all_keys(carrier) for carrier in request_carriers)


@pytest.mark.asyncio
async def test_unlabelled_in_flight_source_run_fails_with_source_labels_invalid_and_starts_no_batch(
    environment: WorkflowEnvironment,
) -> None:
    """A run recorded before labels fails with ``source_labels_invalid`` and publishes nothing.

    Mutants killed: discovery stamping the labels instead of refusing the run, so an
    in-flight run would index unlabelled records; a refusal that retries or that
    starts a batch or builds the connector before failing.
    """
    run = RecordingRun((await stored_mapping()).resolver, observed=True)
    stubs = _StubActivities()
    source = recorded_source_input()
    queues = source.workflow_options.task_queues
    async with AsyncExitStack() as stack:
        for queue in set(queues.as_tuple()):
            worker = Worker(
                environment.client,
                task_queue=queue,
                workflows=[SourceIngestionWorkflow, _Batch],
                activities=[run.activities.discover_source_items, *stubs.all()],
                workflow_runner=UnsandboxedWorkflowRunner(),
            )
            await stack.enter_async_context(worker)
        handle = await environment.client.start_workflow(
            SourceIngestionWorkflow.run,
            source,
            id=f"harborrag-source:{source.task_id}",
            task_queue=queues.discovery,
        )
        with pytest.raises(WorkflowFailureError) as raised:
            await handle.result()
        history = await handle.fetch_history()

    started = EventType.Name(EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED)
    assert terminal_failure_code(raised.value) == "source_labels_invalid"
    assert [event for event in history.events if event.event_type == EventType.Value(started)] == []
    assert stubs.finalized == []
    run.assert_untouched()


@workflow.defn(name="harborrag.source_batch")
class _Batch:
    """A batch child; the run under test must never start it."""

    @workflow.run
    async def run(self, request: object) -> DocumentDispatchSummary:
        """Finish at once; the run under test never starts it."""
        del request
        return DocumentDispatchSummary(published=1)


class _StubActivities:
    """Failure, cancellation and finalization activities the refused run may reach."""

    def __init__(self) -> None:
        self.finalized: list[str] = []

    @activity.defn(name="harborrag.record_source_failure")
    async def record_failure(self, request: SourceFailureInput) -> None:
        """Accept the failure record."""
        del request

    @activity.defn(name="harborrag.finalize_source_ingestion")
    async def finalize(self, request: SourceFinalizationInput) -> SourceIngestionResult:
        """Record the finalization and fail: a refused run must not be finalized."""
        self.finalized.append(request.source.task_id)
        raise AssertionError("a refused run was finalized")

    @activity.defn(name="harborrag.cleanup_source_projections")
    async def cleanup(self, request: object) -> ProjectionCleanupResult:
        """Report that no projection was claimed."""
        del request
        return ProjectionCleanupResult(claimed=0, completed=0, cancelled=0, failed=0)

    def all(self) -> list[Callable[..., Any]]:
        """Return the stubs to register on a worker."""
        return [self.record_failure, self.finalize, self.cleanup]


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    """Start a time-skipping Temporal test server, or skip when it cannot start."""
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except (
        OSError,
        RuntimeError,
    ) as error:  # pragma: no cover - depends on the test-server download
        pytest.skip(f"Temporal test server unavailable: {error}")
    try:
        yield env
    finally:
        await env.shutdown()


def _request_inputs(name: str) -> list[dict[str, Any]]:
    """Decode the start input and every child start input of a history."""
    initiated = EventType.Name(EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED)
    inputs = [_decoded_workflow_input(name)]
    inputs.extend(
        _decode(event["startChildWorkflowExecutionInitiatedEventAttributes"]["input"])
        for event in _events(name)
        if event["eventType"] == initiated
    )
    return inputs


def _all_keys(value: object) -> set[str]:
    """Return every mapping key found anywhere inside ``value``."""
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _all_keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _all_keys(item)}
    return set()


def _events(name: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = json.loads((_HISTORIES / name).read_text())["events"]
    return events


def _decoded_workflow_input(name: str) -> dict[str, Any]:
    started = _events(name)[0]
    assert started["eventType"] == EventType.Name(EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED)
    return _decode(started["workflowExecutionStartedEventAttributes"]["input"])


def _decoded_activity_result(name: str, *, key: str) -> dict[str, Any]:
    """Return the first completed activity result that holds ``key``."""
    completed = EventType.Name(EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED)
    for event in _events(name):
        if event["eventType"] != completed:
            continue
        recorded = event["activityTaskCompletedEventAttributes"].get("result")
        if recorded is None or "data" not in recorded["payloads"][0]:
            continue
        result = _decode(recorded)
        if key in result:
            return result
    raise AssertionError(f"{name} has no activity result with {key}")


def _decode(payloads: dict[str, Any]) -> dict[str, Any]:
    decoded: dict[str, Any] = json.loads(base64.b64decode(payloads["payloads"][0]["data"]))
    return decoded
