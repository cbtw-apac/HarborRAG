"""Discovery failures through the inline executor and a sandboxed Temporal worker."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.converter import DefaultPayloadConverter
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from harborrag_adapters.connectors.policies.network import (
    BlockedDestinationError,
    DestinationPolicy,
    guarded_session,
)
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import IngestionTaskState
from harborrag_engine.control_plane.connection_views import ingestion_view
from harborrag_runtime.ingestion import SourceIngestionService
from harborrag_runtime.temporal.failure_handling import terminal_failure_code
from harborrag_runtime.temporal.sandbox import workflow_sandbox_runner
from harborrag_runtime.temporal.schemas import SourceFailureInput
from harborrag_runtime.temporal.source_workflow import SourceIngestionWorkflow

from ...fixtures.connectors import DescriptorConnector
from ...fixtures.release import (
    build_control_plane,
    build_release_resources,
    build_release_service,
    source_request,
)
from .test_live_discovery_cancel import _activities, _source

pytestmark = pytest.mark.graybox

_BLOCKED = (
    "127.0.0.1 resolves to the private address 127.0.0.1; list the host or its network "
    "in HARBORRAG_CONNECTOR_ALLOWED_HOSTS to allow it"
)


class BlockedConnector(DescriptorConnector):
    """Exercise the production HTTP guard before any socket connects."""

    def discover(self, query: object) -> Iterator[SourceRecord]:
        """Request a private destination with synthetic URL data."""
        with guarded_session(DestinationPolicy(), connector="jira") as session:
            session.get("http://127.0.0.1/private-path?signature=synthetic-value", timeout=2)
        raise AssertionError("the network guard allowed a loopback request")


class UnrelatedFailureConnector(DescriptorConnector):
    """Raise an SDK error whose positional details are private."""

    def discover(self, query: object) -> Iterator[SourceRecord]:
        """Fail without an approved operator message."""
        raise ApplicationError(
            "unavailable", "one", "synthetic-private", type="source_unavailable", non_retryable=True
        )


@pytest.mark.asyncio
async def test_inline_discovery_persists_only_the_blocked_host_guidance(tmp_path: Path) -> None:
    """Keep the original exception and expose the same guidance as a worker run."""
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control, documents=build_release_service(resources)
        )
        request = source_request("blocked-direct")
        with pytest.raises(BlockedDestinationError) as caught:
            await service.ingest(request, BlockedConnector())
        task = await control.tasks.get(request.task_id)

    assert str(caught.value) == _BLOCKED
    assert task is not None
    assert task.status is IngestionTaskState.FAILED
    assert task.summary == {
        "failed_stage": "discovery",
        "error_code": "destination_blocked",
        "error_detail": _BLOCKED,
    }
    assert ingestion_view(task, connection=None)["error_message"] == _BLOCKED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connector_type", "code", "detail"),
    [
        (BlockedConnector, "destination_blocked", _BLOCKED),
        (UnrelatedFailureConnector, "source_unavailable", None),
    ],
)
async def test_worker_records_only_approved_discovery_details(
    tmp_path: Path, connector_type: type[DescriptorConnector], code: str, detail: str | None
) -> None:
    """Run discovery and failure recording against SQLite, then replay the failed workflow."""

    async def connector_for_run(**kwargs: object) -> DescriptorConnector:
        return connector_type()

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    source = _source()
    queue = source.workflow_options.task_queues.discovery
    workflows = [SourceIngestionWorkflow]
    runner = workflow_sandbox_runner(workflows)
    async with control, resources.store, await WorkflowEnvironment.start_time_skipping() as env:
        service = SourceIngestionService(
            control=control, documents=build_release_service(resources)
        )
        activities = _activities(service, connector_for_run)
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=workflows,
            workflow_runner=runner,
            activities=[activities.discover_source_items, activities.record_source_failure],
        ):
            handle = await env.client.start_workflow(
                SourceIngestionWorkflow.run, source, id=source.task_id, task_queue=queue
            )
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()
            history = await handle.fetch_history()
        task = await control.tasks.get(source.task_id)

    assert terminal_failure_code(caught.value) == code
    assert task is not None
    assert task.status is IngestionTaskState.FAILED
    assert task.summary["error_code"] == code
    assert task.summary.get("error_detail") == detail
    assert ingestion_view(task, connection=None)["error_message"] == detail
    (recording,) = [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.activity_task_scheduled_event_attributes.activity_type.name
        == "harborrag.record_source_failure"
    ]
    (recorded,) = DefaultPayloadConverter().from_payloads(
        recording.input.payloads, [SourceFailureInput]
    )
    assert recorded == SourceFailureInput(task_id=source.task_id, error_code=code, detail=detail)
    for event in history.events:
        data = event.SerializeToString()
        assert b"private-path" not in data
        assert b"synthetic-value" not in data
    await Replayer(workflows=workflows, workflow_runner=runner).replay_workflow(history)
