"""Discovery failures through the inline executor and a sandboxed Temporal worker."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Never

import pytest
from temporalio.client import WorkflowFailureError, WorkflowHistory
from temporalio.converter import DefaultPayloadConverter
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from harborrag_adapters.connectors.base import BaseConnector
from harborrag_adapters.connectors.policies.network import (
    BlockedDestinationError,
    DestinationPolicy,
    guarded_session,
)
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import IngestionTaskState
from harborrag_core.testing.control_plane_fakes import FakeConnectionRevisionRepository
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_engine.control_plane.connection_views import ingestion_view
from harborrag_runtime.connections import default_secret_resolver
from harborrag_runtime.execution.task_registry import IngestionTaskRegistry
from harborrag_runtime.ingestion import SourceIngestionService
from harborrag_runtime.ingestion.connections import ConnectorPool
from harborrag_runtime.temporal.failure_handling import terminal_failure_code
from harborrag_runtime.temporal.sandbox import workflow_sandbox_runner
from harborrag_runtime.temporal.schemas import SourceFailureInput, SourceIngestionInput
from harborrag_runtime.temporal.source_workflow import SourceIngestionWorkflow

from ...connection_support import resolved_connection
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


class FailingDiscoveryConnector(BaseConnector):
    """A connector whose discovery failure must stop the run before loading."""

    def load(self, record: SourceRecord) -> Never:
        """Fail the test if discovery hands off a document."""
        raise AssertionError("unexpected document load after discovery failure")


class BlockedConnector(FailingDiscoveryConnector):
    """Exercise the production HTTP guard before any socket connects."""

    def discover(self, query: object = None) -> Iterator[SourceRecord]:
        """Request a private destination with synthetic URL data."""
        with guarded_session(DestinationPolicy(), connector="jira") as session:
            session.get("http://127.0.0.1/private-path?signature=synthetic-value", timeout=2)
        raise AssertionError("the network guard allowed a loopback request")


class UnrelatedFailureConnector(FailingDiscoveryConnector):
    """Raise an SDK error whose positional details are private."""

    def discover(self, query: object = None) -> Iterator[SourceRecord]:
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
    tmp_path: Path, connector_type: type[BaseConnector], code: str, detail: str | None
) -> None:
    """Run discovery and failure recording against SQLite, then replay the failed workflow."""

    async def connector_for_run(**kwargs: object) -> BaseConnector:
        return connector_type()

    await _assert_failed_discovery(tmp_path, _source(), connector_for_run, code, detail)


@pytest.mark.asyncio
async def test_missing_env_secret_stops_discovery_on_the_first_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Exercise the worker's environment lookup and the failure stored by Temporal."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    source = _source()
    connection = resolved_connection(
        "github",
        tenant_id=source.tenant_id,
        source_key=source.connection_id,
        credentials={"method": "pat", "token": {"secret_ref": "env:GITHUB_TOKEN"}},
        config={"owner": "acme", "repo": "handbook"},
    )
    revisions = FakeConnectionRevisionRepository()
    await revisions.save(connection.snapshot)
    pool = ConnectorPool(
        revisions=revisions,
        secrets=default_secret_resolver(FakeSecrets()),
        destination_policy=DestinationPolicy(),
    )
    source = replace(
        source, connector_type=connection.provider, configuration_fingerprint=connection.fingerprint
    )
    history = await _assert_failed_discovery(
        tmp_path, source, pool.connector, "env_secret_unavailable", None
    )
    (warning,) = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "connections.env_secret_unavailable"
    ]
    assert warning.__dict__["env_var"] == "GITHUB_TOKEN"
    assert warning.__dict__["reason"] == "unset"
    (failed,) = [
        event.activity_task_failed_event_attributes
        for event in history.events
        if event.HasField("activity_task_failed_event_attributes")
    ]
    failure = failed.failure.application_failure_info
    assert failure.type == "env_secret_unavailable"
    assert failure.non_retryable
    assert not failure.details.payloads
    started = next(event for event in history.events if event.event_id == failed.started_event_id)
    assert started.activity_task_started_event_attributes.attempt == 1
    assert all(b"GITHUB_TOKEN" not in event.SerializeToString() for event in history.events)


async def _assert_failed_discovery(
    tmp_path: Path,
    source: SourceIngestionInput,
    connector_for_run: Callable[..., Awaitable[object]],
    code: str,
    detail: str | None,
) -> WorkflowHistory:
    """Run a real worker, verify the persisted failure, then replay its history."""
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    queue = source.workflow_options.task_queues.discovery
    workflows = [SourceIngestionWorkflow]
    runner = workflow_sandbox_runner(workflows)
    async with control, resources.store, await WorkflowEnvironment.start_time_skipping() as env:
        # Secret resolution can fail before discovery has a chance to start a scan.
        await IngestionTaskRegistry(control).register(source)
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
    return history
