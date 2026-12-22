"""Pause-relay teardown against the Temporal test server.

The relay forwards the parent's pause/resume to the running batch child. When the
batch closes while the relay is still persisting a pause or resume, tearing the
relay down must not turn a successful (or gracefully cancelled) run into FAILED.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from temporalio import activity, workflow
from temporalio.api.common.v1 import WorkflowExecution
from temporalio.api.workflowservice.v1 import (
    DescribeWorkflowExecutionRequest,
    UnpauseWorkflowExecutionRequest,
)
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from harborrag_runtime.config.temporal import TemporalConnectionConfig, TemporalRuntimeConfig
from harborrag_runtime.temporal import source_activities as source_activities_module
from harborrag_runtime.temporal.client import IngestionTemporalClient
from harborrag_runtime.temporal.maintenance_schemas import ProjectionCleanupResult
from harborrag_runtime.temporal.schemas import (
    DocumentDispatchSummary,
    SourceBatchStatus,
    SourceDiscoveryResult,
    SourceFinalizationInput,
    SourceIngestionInput,
    SourceIngestionResult,
    SourceIngestionStatus,
    WorkflowArtifactReference,
    WorkflowExecutionControlInput,
)
from harborrag_runtime.temporal.source_activities import SourceActivitiesMixin
from harborrag_runtime.temporal.source_workflow import SourceIngestionWorkflow

from .test_client import _source

pytestmark = pytest.mark.graybox

_HISTORIES = Path(__file__).parent / "histories"
_TEARDOWN_PATCH = "harborrag-source-pause-relay-teardown"
_SIGNAL_ONLY_PAUSE_PATCH = "harborrag-source-signal-only-batch-pause"
_NATIVE_BATCH_PAUSE_PATCH = "harborrag-native-batch-pause"


@workflow.defn(name="harborrag.source_batch")
class _Batch:
    """A batch child that finishes when told to, or on a graceful cancel.

    While held it stays open, as a natively paused batch makes no progress until
    it is unpaused.
    """

    def __init__(self) -> None:
        self._done = False
        self._held = False
        self._paused = False
        self._cancel_requested = False
        self._signals: list[str] = []

    @workflow.run
    async def run(self, request: Any) -> DocumentDispatchSummary:
        del request
        await workflow.wait_condition(lambda: self._done and not self._held)
        return DocumentDispatchSummary(published=1)

    @workflow.signal
    def finish(self) -> None:
        self._done = True

    @workflow.signal
    def hold(self) -> None:
        self._held = True

    @workflow.signal
    def release(self) -> None:
        self._held = False

    @workflow.signal
    def pause(self) -> None:
        self._paused = not self._cancel_requested
        self._signals.append("pause")

    @workflow.signal
    def resume(self) -> None:
        self._paused = False
        self._signals.append("resume")

    @workflow.signal
    def request_graceful_cancel(self) -> None:
        self._cancel_requested = True
        self._paused = False
        self._done = True

    @workflow.query
    def get_status(self) -> SourceBatchStatus:
        return SourceBatchStatus(
            task_id="task",
            status="PAUSED" if self._paused else "RUNNING",
            paused=self._paused,
            cancel_requested=self._cancel_requested,
        )

    @workflow.query
    def signals(self) -> list[str]:
        return self._signals


class _Activities:
    """Stub activities; any named in ``blocking`` waits until released.

    With a ``client``, the stub batch pause and unpause hold and release the batch
    child, so it cannot close before it is unpaused, as a natively paused one cannot.
    """

    def __init__(self, *blocking: str, native_pause_applied: bool | None = None) -> None:
        self.native_pause_applied = native_pause_applied
        self.client: Client | None = None
        self.calls: list[str] = []
        self.entered = {name: asyncio.Event() for name in blocking}
        self.released = {name: asyncio.Event() for name in blocking}

    async def _record(self, name: str) -> None:
        self.calls.append(name)
        if name in self.entered:
            self.entered[name].set()
            await self.released[name].wait()

    async def _signal_batch(self, request: Any, signal: str) -> None:
        if self.client is None:
            return
        workflow_id = request["workflow_id"] if isinstance(request, dict) else request.workflow_id
        with suppress(RPCError):
            await self.client.get_workflow_handle(workflow_id).signal(signal)

    @activity.defn(name="harborrag.discover_source_items")
    async def discover(self, request: Any) -> SourceDiscoveryResult:
        del request
        await self._record("discover")
        return SourceDiscoveryResult(
            scan_id="scan-1",
            plan_reference=WorkflowArtifactReference(
                bucket="artifacts",
                key="source-plans/scan-1.json",
                sha256="0" * 64,
                byte_size=1,
                media_type="application/json",
            ),
            document_count=1,
        )

    @activity.defn(name="harborrag.pause_source_ingestion")
    async def pause(self, request: Any) -> None:
        del request
        await self._record("pause")

    @activity.defn(name="harborrag.resume_source_ingestion")
    async def resume(self, request: Any) -> None:
        del request
        await self._record("resume")

    @activity.defn(name="harborrag.pause_workflow_execution")
    async def pause_execution(self, request: Any) -> bool | None:
        del request
        await self._record("pause_execution")
        return self.native_pause_applied

    @activity.defn(name="harborrag.pause_batch_execution")
    async def pause_batch_execution(self, request: Any) -> None:
        await self._signal_batch(request, "hold")
        await self._record("pause_batch_execution")

    @activity.defn(name="harborrag.unpause_workflow_execution")
    async def unpause_execution(self, request: Any) -> None:
        await self._record("unpause_execution")
        await self._signal_batch(request, "release")

    @activity.defn(name="harborrag.record_source_failure")
    async def record_failure(self, request: Any) -> None:
        del request
        await self._record("record_source_failure")

    @activity.defn(name="harborrag.cancel_source_ingestion")
    async def cancel(self, request: Any) -> None:
        del request
        await self._record("cancel")

    @activity.defn(name="harborrag.finalize_source_ingestion")
    async def finalize(self, request: SourceFinalizationInput) -> SourceIngestionResult:
        await self._record("finalize")
        return SourceIngestionResult(
            task_id=request.source.task_id,
            scan_id="scan-1",
            discovered=1,
            published=request.summary.published,
            unchanged=0,
            failed=0,
            removal_candidates=(),
            unresolved_relations=0,
        )

    @activity.defn(name="harborrag.cleanup_source_projections")
    async def cleanup(self, request: Any) -> ProjectionCleanupResult:
        del request
        await self._record("cleanup")
        return ProjectionCleanupResult(claimed=0, completed=0, cancelled=0, failed=0)

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.discover,
            self.pause,
            self.resume,
            self.pause_execution,
            self.pause_batch_execution,
            self.unpause_execution,
            self.record_failure,
            self.cancel,
            self.finalize,
            self.cleanup,
        ]


class _DelayedNativePause(SourceActivitiesMixin):
    def __init__(self, client: Client) -> None:
        self._temporal_client = client
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @activity.defn(name="harborrag.pause_workflow_execution")
    async def pause_workflow_execution(self, request: WorkflowExecutionControlInput) -> bool:
        self.entered.set()
        await self.release.wait()
        return await super().pause_workflow_execution(request)


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as error:  # pragma: no cover - depends on the test-server download
        pytest.skip(f"Temporal test server unavailable: {error}")
    try:
        yield env
    finally:
        await env.shutdown()


@asynccontextmanager
async def _source_run(
    environment: WorkflowEnvironment,
    activities: _Activities,
    *,
    native_pause: bool = False,
    stub_native_control: bool = False,
    control: SourceActivitiesMixin | None = None,
) -> AsyncIterator[tuple[WorkflowHandle[Any, Any], WorkflowHandle[Any, Any]]]:
    """Start one single-batch source run; yield its handle and the batch child's."""

    task_id = f"task-{uuid.uuid4().hex[:8]}"
    source: SourceIngestionInput = replace(_source(), task_id=task_id)
    if native_pause:
        queues = source.workflow_options.task_queues
        isolated_queues = replace(
            queues,
            **{field.name: f"{getattr(queues, field.name)}-{task_id}" for field in fields(queues)},
        )
        source = replace(
            source,
            workflow_options=replace(
                source.workflow_options, task_queues=isolated_queues, native_pause=True
            ),
        )
    control = control or SourceActivitiesMixin()
    control._temporal_client = environment.client
    registered = [*activities.all(), control.close_cancelled_source_execution]
    if stub_native_control:
        activities.client = environment.client
    if native_pause and not stub_native_control:
        registered.remove(activities.pause_execution)
        registered.remove(activities.pause_batch_execution)
        registered.remove(activities.unpause_execution)
        registered.append(control.pause_workflow_execution)
        registered.append(control.pause_batch_execution)
        # A natively paused batch is released only by the real unpause.
        registered.append(control.unpause_workflow_execution)
    workers = [
        Worker(
            environment.client,
            task_queue=queue,
            workflows=[SourceIngestionWorkflow, _Batch],
            activities=registered,
            workflow_runner=UnsandboxedWorkflowRunner(),
        )
        for queue in set(source.workflow_options.task_queues.as_tuple())
    ]
    runs = [asyncio.create_task(worker.run()) for worker in workers]
    try:
        # Activities here block on test events, not timers; skipping time would
        # only fire their timeouts.
        with environment.auto_time_skipping_disabled():
            handle = await environment.client.start_workflow(
                SourceIngestionWorkflow.run,
                source,
                id=f"harborrag-source:{task_id}",
                task_queue=source.workflow_options.task_queues.discovery,
            )
            child = environment.client.get_workflow_handle(f"harborrag-source-batch:{task_id}:0")
            await _until(lambda: _exists(child))
            try:
                yield handle, child
            except BaseException:
                if native_pause:
                    with suppress(RPCError):
                        await handle.terminate()
                    with suppress(RPCError):
                        await child.terminate()
                raise
    finally:
        for worker in workers:
            await worker.shutdown()
        await asyncio.gather(*runs, return_exceptions=True)


async def _exists(handle: WorkflowHandle[Any, Any]) -> bool:
    try:
        await handle.describe()
    except Exception:
        return False
    return True


async def _closed(handle: WorkflowHandle[Any, Any]) -> bool:
    return (await handle.describe()).status is WorkflowExecutionStatus.COMPLETED


async def _until(check: Callable[[], Any], *, attempts: int = 200) -> None:
    for _ in range(attempts):
        if await check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was never satisfied")


async def _status(handle: WorkflowHandle[Any, Any]) -> dict[str, Any]:
    status: dict[str, Any] = await handle.query("get_status", result_type=dict)
    return status


async def _pause_applied(handle: WorkflowHandle[Any, Any]) -> bool:
    return bool((await _status(handle))["pause_applied"])


async def _outcome(handle: WorkflowHandle[Any, Any]) -> str:
    try:
        result = await asyncio.wait_for(handle.result(), 30)
    except WorkflowFailureError as error:
        return f"FAILED {type(error.cause).__name__}: {error.cause}"
    return str(result.status)


async def run_batch_closes_while_pause_persists(
    environment: WorkflowEnvironment,
) -> tuple[_Activities, str, WorkflowHandle[Any, Any]]:
    activities = _Activities("pause")
    async with _source_run(environment, activities) as (handle, child):
        await handle.signal("pause")
        await asyncio.wait_for(activities.entered["pause"].wait(), 10)
        assert "HarborRAGIngestionStatus" not in await (await handle.describe()).memo()
        # The batch's last documents land while the relay persists the pause.
        await child.signal("finish")
        await _until(lambda: _closed(child))
        activities.released["pause"].set()
        # The operator's pause still holds: the run stops at the batch boundary.
        await _until(lambda: _pause_applied(handle))
        assert (await _status(handle))["status"] == "PAUSED"
        description = await handle.describe()
        assert description.status is WorkflowExecutionStatus.RUNNING
        assert await description.memo_value("HarborRAGIngestionStatus") == "paused"
        await handle.signal("resume")
        return activities, await _outcome(handle), handle


async def run_cancel_while_resume_persists(
    environment: WorkflowEnvironment,
) -> tuple[_Activities, str, WorkflowHandle[Any, Any]]:
    activities = _Activities("resume")
    async with _source_run(environment, activities) as (handle, child):
        await handle.signal("pause")
        await _until(lambda: _pause_applied(handle))
        # Cancel clears the pause, so the relay starts persisting a resume while
        # the batch child takes the forwarded cancel and closes.
        await handle.signal("request_graceful_cancel")
        await asyncio.wait_for(activities.entered["resume"].wait(), 10)
        await _until(lambda: _closed(child))
        activities.released["resume"].set()
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), 30)
        result = await handle.query("get_graceful_cancel_result", result_type=SourceIngestionResult)
        return activities, result.status, handle


async def run_pause_then_resume_mid_batch(
    environment: WorkflowEnvironment,
) -> tuple[_Activities, str, WorkflowHandle[Any, Any]]:
    activities = _Activities()
    async with _source_run(environment, activities) as (handle, child):
        await handle.signal("pause")
        await _until(lambda: _pause_applied(handle))
        assert await (await handle.describe()).memo_value("HarborRAGIngestionStatus") == "paused"
        await handle.signal("resume")
        # Let the relay finish forwarding the resume before the batch closes.
        await _until(lambda: _received(child, "resume"))
        assert "HarborRAGIngestionStatus" not in await (await handle.describe()).memo()
        await child.signal("finish")
        return activities, await _outcome(handle), handle


async def run_repeated_pause_resume_mid_batch(
    environment: WorkflowEnvironment, cycles: int
) -> tuple[_Activities, str, WorkflowHandle[Any, Any]]:
    activities = _Activities()
    async with _source_run(environment, activities) as (handle, child):
        for cycle in range(1, cycles + 1):
            await handle.signal("pause")
            await _until(lambda: _pause_applied(handle))
            await handle.signal("resume")
            await _until(lambda cycle=cycle: _received(child, "resume", times=cycle))
        await child.signal("finish")
        return activities, await _outcome(handle), handle


async def _received(child: WorkflowHandle[Any, Any], signal: str, *, times: int = 1) -> bool:
    try:
        signals = await child.query("signals", result_type=list)
    except ValueError as error:
        # Temporal rejects queries to a natively paused batch, and the SDK cannot
        # decode that rejection's PAUSED (8) status; the batch has yet to be released.
        if "8 is not a valid WorkflowExecutionStatus" not in str(error):
            raise
        return False
    return signals.count(signal) >= times


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["resume", "native_unpause", "cancel", "racing_resume"])
async def test_native_pause_can_be_released(action: str) -> None:
    target = os.environ.get("HARBORRAG_NATIVE_PAUSE_TEST_TARGET")
    if not target:
        pytest.skip("requires a disposable Temporal server with native pause enabled")
    sdk = await Client.connect(
        target, namespace=os.environ.get("HARBORRAG_NATIVE_PAUSE_TEST_NAMESPACE", "default")
    )
    config = TemporalRuntimeConfig(
        connection=TemporalConnectionConfig(namespace=sdk.namespace),
        workflow_native_pause=True,
    )
    client = IngestionTemporalClient(sdk, config)
    activities = _Activities()
    delayed = _DelayedNativePause(sdk) if action == "racing_resume" else None
    async with _source_run(
        WorkflowEnvironment.from_client(sdk), activities, native_pause=True, control=delayed
    ) as (
        handle,
        child,
    ):
        task_id = handle.id.split(":", 1)[1]
        if delayed is not None:
            pause = asyncio.create_task(client.pause(task_id))
            await asyncio.wait_for(delayed.entered.wait(), 5)
            resume = asyncio.create_task(client.resume(task_id))
            try:
                await _until(lambda: _resume_is_pending(handle))
            finally:
                delayed.release.set()
            await asyncio.gather(pause, resume)
        else:
            await client.pause(task_id)
            assert await client.execution_status(task_id) == "paused"
            # The batch used to stay Running while only the run read Paused.
            assert await _native_status(sdk, child.id) == "paused"
        if action != "cancel":
            if action == "native_unpause":
                # The Temporal UI only unpauses the selected root execution.
                await sdk.workflow_service.unpause_workflow_execution(
                    UnpauseWorkflowExecutionRequest(
                        namespace=sdk.namespace,
                        workflow_id=handle.id,
                        run_id=handle.first_execution_run_id or "",
                        request_id=uuid.uuid4().hex,
                    )
                )
            elif delayed is None:
                await client.resume(task_id)
            await _until(lambda: _received(child, "resume"))
            assert await _received(child, "pause")
            await child.signal("finish")
            assert (await client.result(task_id)).status == "COMPLETED"
            assert await client.execution_status(task_id) == "completed"
            assert await _native_status(sdk, child.id) == "completed"
            assert activities.calls.count("resume") == 1
            assert "HarborRAGIngestionStatus" not in await (await handle.describe()).memo()
        else:
            await client.cancel(task_id)
            assert (await client.result(task_id)).status == "CANCELLED"
            assert await client.execution_status(task_id) == "canceled"
            await _until(lambda: _batch_closed(sdk, child.id))
            assert await _received(child, "pause")
        assert await _replay_failure(await handle.fetch_history()) is None


async def _native_status(sdk: Client, workflow_id: str) -> str:
    """The execution status as Temporal reports it; the SDK enum lacks PAUSED (8)."""
    raw = await sdk.workflow_service.describe_workflow_execution(
        DescribeWorkflowExecutionRequest(
            namespace=sdk.namespace, execution=WorkflowExecution(workflow_id=workflow_id)
        )
    )
    code = raw.workflow_execution_info.status
    return "paused" if code == 8 else WorkflowExecutionStatus(code).name.lower()


async def _batch_closed(sdk: Client, workflow_id: str) -> bool:
    return await _native_status(sdk, workflow_id) not in {"running", "paused"}


async def _resume_is_pending(handle: WorkflowHandle[Any, Any]) -> bool:
    status = await _status(handle)
    return bool(status["native_pause_pending"] and not status["paused"])


@pytest.mark.asyncio
async def test_batch_closing_while_the_relay_persists_a_pause_pauses_at_the_boundary(
    environment: WorkflowEnvironment,
) -> None:
    activities, outcome, handle = await run_batch_closes_while_pause_persists(environment)

    assert outcome == "COMPLETED"
    assert "record_source_failure" not in activities.calls
    assert activities.calls[-2:] == ["finalize", "cleanup"]
    history = await handle.fetch_history()
    assert _TEARDOWN_PATCH in _patch_ids(history)
    assert await _replay_failure(history) is None


@pytest.mark.asyncio
async def test_cancel_while_the_relay_persists_a_resume_cancels_the_run(
    environment: WorkflowEnvironment,
) -> None:
    activities, outcome, handle = await run_cancel_while_resume_persists(environment)

    assert outcome == "CANCELLED"
    description = await handle.describe()
    assert description.status is WorkflowExecutionStatus.CANCELED
    assert await description.memo_value("HarborRAGIngestionStatus") == "cancelled"
    assert "record_source_failure" not in activities.calls
    assert "cancel" in activities.calls
    history = await handle.fetch_history()
    assert _TEARDOWN_PATCH in _patch_ids(history)
    assert await _replay_failure(history) is None


@pytest.mark.asyncio
async def test_pause_and_resume_mid_batch_complete_the_run(
    environment: WorkflowEnvironment,
) -> None:
    activities, outcome, handle = await run_pause_then_resume_mid_batch(environment)

    assert outcome == "COMPLETED"
    assert activities.calls.count("pause") == 1
    assert activities.calls.count("resume") == 1
    # An idle relay is torn down as before, so ordinary histories carry no marker.
    assert _TEARDOWN_PATCH not in _patch_ids(await handle.fetch_history())


@pytest.mark.asyncio
async def test_repeated_pause_and_resume_mid_batch_never_natively_pause_the_batch(
    environment: WorkflowEnvironment,
) -> None:
    activities, outcome, handle = await run_repeated_pause_resume_mid_batch(environment, 10)

    assert outcome == "COMPLETED"
    assert activities.calls.count("pause") == 10
    assert activities.calls.count("resume") == 10
    assert "pause_execution" not in activities.calls
    assert "pause_batch_execution" not in activities.calls
    assert activities.calls.count("unpause_execution") == 10
    history = await handle.fetch_history()
    assert _SIGNAL_ONLY_PAUSE_PATCH in _patch_ids(history)
    assert await _replay_failure(history) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("release", ["resume", "cancel"])
async def test_native_pause_pauses_the_batch_before_the_run_and_releases_it(
    environment: WorkflowEnvironment, release: str
) -> None:
    # The batch used to stay Running in Temporal while only the run read Paused.
    activities = _Activities()
    async with _source_run(
        environment, activities, native_pause=True, stub_native_control=True
    ) as (handle, child):
        await handle.signal("pause")
        await _until(lambda: _pause_applied(handle))
        assert activities.calls[-3:] == ["pause", "pause_batch_execution", "pause_execution"]
        if release == "resume":
            await handle.signal("resume")
            await _until(lambda: _received(child, "resume"))
            await child.signal("finish")
            outcome = await _outcome(handle)
        else:
            await handle.signal("request_graceful_cancel")
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), 30)
            result = await handle.query(
                "get_graceful_cancel_result", result_type=SourceIngestionResult
            )
            outcome = result.status
    assert outcome == ("COMPLETED" if release == "resume" else "CANCELLED")
    unpaused = activities.calls.index("unpause_execution")
    assert unpaused > activities.calls.index("pause_batch_execution")
    history = await handle.fetch_history()
    assert _NATIVE_BATCH_PAUSE_PATCH in _patch_ids(history)
    assert await _replay_failure(history) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("new_pause", [False, True], ids=["ui-unpause", "newer-pause"])
async def test_native_unpause_releases_only_the_matching_ingestion_pause(
    environment: WorkflowEnvironment, new_pause: bool
) -> None:
    activities = _Activities("pause_execution", native_pause_applied=True)
    async with _source_run(
        environment, activities, native_pause=True, stub_native_control=True
    ) as (handle, child):
        await handle.signal("pause")
        await asyncio.wait_for(activities.entered["pause_execution"].wait(), 10)
        if new_pause:
            await handle.signal("resume")
            await handle.signal("pause")
        # An accepted native pause's result reaches the workflow on unpause.
        activities.released["pause_execution"].set()
        if new_pause:
            await _until(lambda: _pause_applied(handle))
            assert (await _status(handle))["paused"]
            assert await child.query("signals") == ["pause"]
            await handle.signal("resume")
        await _until(lambda: _received(child, "resume"))
        await child.signal("finish")
        assert await _outcome(handle) == "COMPLETED"
        assert activities.calls.count("resume") == 1
        assert await _replay_failure(await handle.fetch_history()) is None


@pytest.mark.asyncio
async def test_pause_without_native_pause_leaves_the_batch_running(
    environment: WorkflowEnvironment,
) -> None:
    activities, outcome, handle = await run_pause_then_resume_mid_batch(environment)

    assert outcome == "COMPLETED"
    assert "pause_batch_execution" not in activities.calls
    assert _NATIVE_BATCH_PAUSE_PATCH not in _patch_ids(await handle.fetch_history())


def _batch_control(
    monkeypatch: pytest.MonkeyPatch, status: SourceBatchStatus, *, supported: bool = True
) -> tuple[SourceActivitiesMixin, AsyncMock]:
    activities = SourceActivitiesMixin()
    pause = AsyncMock()
    activities._temporal_client = SimpleNamespace(
        namespace="harborrag",
        workflow_service=SimpleNamespace(pause_workflow_execution=pause),
        get_workflow_handle=lambda *_args, **_kwargs: SimpleNamespace(
            query=AsyncMock(return_value=status)
        ),
    )
    monkeypatch.setattr(
        SourceActivitiesMixin, "_supports_native_pause", AsyncMock(return_value=supported)
    )
    monkeypatch.setattr(
        source_activities_module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id="harborrag-source:task-1", activity_id="7"),
    )
    return activities, pause


@pytest.mark.asyncio
async def test_native_batch_pause_pauses_a_paused_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    activities, pause = _batch_control(
        monkeypatch, SourceBatchStatus("task-1", "PAUSED", True, False)
    )

    await activities.pause_batch_execution(
        WorkflowExecutionControlInput(workflow_id="harborrag-source-batch:task-1:0")
    )

    pause.assert_awaited_once()
    assert pause.await_args.args[0].workflow_id == "harborrag-source-batch:task-1:0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "supported"),
    [
        (SourceBatchStatus("task-1", "PAUSED", True, False), False),
        (SourceBatchStatus("task-1", "RUNNING", False, False), True),
        (SourceBatchStatus("task-1", "CANCELLING", False, True), True),
    ],
    ids=["unsupported-server", "resumed", "cancelled"],
)
async def test_native_batch_pause_skips_rpc_when_unsafe_or_released(
    monkeypatch: pytest.MonkeyPatch, status: SourceBatchStatus, supported: bool
) -> None:
    activities, pause = _batch_control(monkeypatch, status, supported=supported)

    await activities.pause_batch_execution(
        WorkflowExecutionControlInput(workflow_id="harborrag-source-batch:task-1:0")
    )

    pause.assert_not_awaited()


def test_the_pre_patch_histories_are_present() -> None:
    # An empty parametrize set skips silently; the replay check must not vanish.
    assert len(list(_HISTORIES.glob("*.json"))) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    sorted(path.name for path in _HISTORIES.glob("*.json")),
)
async def test_histories_recorded_before_the_relay_teardown_patch_still_replay(
    history: str,
) -> None:
    # Captured from the pre-patch workflow; the first two closed FAILED there.
    recorded = WorkflowHistory.from_json(
        "harborrag-source:replay", (_HISTORIES / history).read_text()
    )

    assert await _replay_failure(recorded) is None


def _patch_ids(history: WorkflowHistory) -> set[str]:
    return {
        json.loads(payload.data)["id"]
        for event in history.events
        if event.HasField("marker_recorded_event_attributes")
        for payload in event.marker_recorded_event_attributes.details["patch-data"].payloads
    }


async def _replay_failure(history: WorkflowHistory) -> Exception | None:
    replayer = Replayer(
        workflows=[SourceIngestionWorkflow, _Batch],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    result = await replayer.replay_workflow(history, raise_on_replay_failure=False)
    return result.replay_failure


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [RPCStatusCode.FAILED_PRECONDITION, RPCStatusCode.NOT_FOUND])
@pytest.mark.parametrize("operation", ["pause_workflow_execution", "unpause_workflow_execution"])
async def test_native_control_of_a_closed_batch_is_a_no_op(
    monkeypatch: pytest.MonkeyPatch, status: RPCStatusCode, operation: str
) -> None:
    # The relay now finishes its step after the batch closes; the native call
    # then targets a closed child and must not retry until it fails the run.
    activities = SourceActivitiesMixin()
    activities._temporal_client = SimpleNamespace(
        namespace="harborrag",
        workflow_service=SimpleNamespace(
            **{operation: AsyncMock(side_effect=RPCError("workflow closed", status, b""))}
        ),
    )
    monkeypatch.setattr(
        "harborrag_runtime.temporal.source_activities.activity.info",
        lambda: SimpleNamespace(workflow_id="harborrag-source:task-1", activity_id="7"),
    )

    await getattr(activities, operation)(
        WorkflowExecutionControlInput(workflow_id="harborrag-source-batch:task-1:0")
    )


@pytest.mark.asyncio
async def test_timed_out_native_pause_does_not_send_a_late_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def stalled_version_check(client: Client) -> bool:
        del client
        await release.wait()
        return True

    activities = SourceActivitiesMixin()
    pause = AsyncMock()
    activities._temporal_client = SimpleNamespace(
        namespace="harborrag",
        workflow_service=SimpleNamespace(pause_workflow_execution=pause),
    )
    monkeypatch.setattr(
        SourceActivitiesMixin, "_supports_native_pause", staticmethod(stalled_version_check)
    )
    monkeypatch.setattr(
        source_activities_module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id="harborrag-source:task-1", activity_id="7"),
    )
    monkeypatch.setattr(source_activities_module, "_NATIVE_PAUSE_RPC_BUDGET_SECONDS", 0.01)
    task = asyncio.create_task(
        activities.pause_workflow_execution(
            WorkflowExecutionControlInput(workflow_id="harborrag-source:task-1", run_id="run-1")
        )
    )
    try:
        done, _ = await asyncio.wait({task}, timeout=0.25)
        assert task in done
        assert isinstance(task.exception(), TimeoutError)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    pause.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        SourceIngestionStatus("task-1", "RUNNING", False, False, native_pause_pending=True),
        SourceIngestionStatus("task-1", "CANCELLING", False, True, native_pause_pending=True),
        SourceIngestionStatus("task-1", "PAUSED", True, False),
    ],
    ids=["resumed", "cancelled", "expired"],
)
async def test_queued_native_pause_skips_rpc_after_release(
    monkeypatch: pytest.MonkeyPatch, status: SourceIngestionStatus
) -> None:
    activities = SourceActivitiesMixin()
    pause = AsyncMock()
    query = AsyncMock(return_value=status)
    activities._temporal_client = SimpleNamespace(
        namespace="harborrag",
        workflow_service=SimpleNamespace(pause_workflow_execution=pause),
        get_workflow_handle=lambda *_args, **_kwargs: SimpleNamespace(query=query),
    )
    monkeypatch.setattr(
        SourceActivitiesMixin, "_supports_native_pause", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        source_activities_module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id="harborrag-source:task-1", activity_id="7"),
    )
    applied = await activities.pause_workflow_execution(
        WorkflowExecutionControlInput(workflow_id="harborrag-source:task-1", run_id="run-1")
    )
    assert applied is False
    pause.assert_not_awaited()
