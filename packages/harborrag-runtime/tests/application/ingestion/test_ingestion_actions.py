"""Run actions follow the allowed-state table, wait for the target and answer with the run."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    IngestionActionStateError,
    IngestionAlreadyPausedError,
    IngestionCursorError,
    IngestionNotFoundError,
)
from harborrag_core.domain.connection import ConnectionBuilder
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import IngestionTaskState, TaskDocumentResult
from harborrag_core.schemas.ids import DocumentId
from harborrag_core.testing.control_plane_fakes import FakeConnectionRepository
from harborrag_engine.control_plane.connection_views import IngestionLinks
from harborrag_engine.ingestion.operations import (
    ACTION_WAIT_SECONDS,
    ControlAction,
    IngestionOperations,
    IngestionRuns,
)
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey
from harborrag_runtime.application.control_plane.connections import ConnectionService
from harborrag_runtime.application.ingestion.service import IngestionApplicationService
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.errors import (
    RuntimeConnectionError,
    WorkflowNotFoundError,
    WorkflowNotRunningError,
    WorkflowOperationError,
)
from harborrag_runtime.execution.task_registry import IngestionTaskRegistry
from harborrag_runtime.ingestion_contracts import IngestionExecutionStatus
from harborrag_runtime.testing.connection_fakes import FakeSecrets, fake_control_plane

from ..application_fixtures import (
    FakeTemporalClient,
    public_ingestion_command,
)
from ..application_fixtures import (
    service_resources as service_resources,
)

pytestmark = pytest.mark.unit

_TENANT = "ACME"
_Resources = tuple[IngestionApplicationService, IngestionControlPlaneDatabase, FakeTemporalClient]


class _Clock:
    """Stands in for ``asyncio.sleep``: records the waits and runs an optional hook."""

    def __init__(self) -> None:
        self.waits: list[float] = []
        self.on_wait: Callable[[], Awaitable[None]] | None = None

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        if self.on_wait is not None:
            await self.on_wait()


def _operations(resources: _Resources, clock: _Clock) -> IngestionOperations:
    service, control, _ = resources

    async def runs() -> IngestionRuns:
        return IngestionTaskRegistry(control)

    return IngestionOperations(
        connections=lambda: FakeConnectionRepository(),
        runs=runs,
        links=IngestionLinks(None, "default", None),
        actions=service,
        sleep=clock.sleep,
    )


async def _start(
    resources: _Resources, state: IngestionTaskState = IngestionTaskState.RUNNING
) -> str:
    service, control, _ = resources
    accepted = await service.submit(public_ingestion_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    if state is not IngestionTaskState.PENDING:
        await control.tasks.transition(task_id, IngestionTaskState.RUNNING)
    if state is IngestionTaskState.PAUSED:
        await control.tasks.transition(task_id, IngestionTaskState.PAUSED)
    return task_id


async def _finish_with_failures(
    resources: _Resources, task_id: str, state: IngestionTaskState, failures: int
) -> None:
    _, control, _ = resources
    for index in range(failures):
        await control.tasks.record_document_result(
            TaskDocumentResult(
                task_id=task_id,
                document_id=DocumentId(f"document:{index}"),
                status="failed",
                result={
                    "safe_error_code": "vector_write_failed",
                    "failure_stage": "WriteVectorProjection",
                    "retryable": True,
                },
            )
        )
    await control.tasks.finalize(task_id, state, summary={"stage": "COMPLETED"})


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [IngestionTaskState.PENDING, IngestionTaskState.RUNNING])
async def test_get_reflects_native_temporal_pause_and_unpause(
    service_resources: _Resources, state: IngestionTaskState
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources, state)
    operations = _operations(service_resources, _Clock())
    initial = await operations.get(tenant_id=_TENANT, ingestion_id=task_id)
    temporal.statuses[task_id] = "paused"

    paused = await operations.get(tenant_id=_TENANT, ingestion_id=task_id)
    repeated = await operations.get(tenant_id=_TENANT, ingestion_id=task_id)

    assert paused["status"] == repeated["status"] == "paused"
    assert paused["finished_at"] is None
    assert paused["counters"] == initial["counters"]
    stored = await control.tasks.get(task_id)
    assert stored is not None and stored.status is state

    temporal.statuses[task_id] = "running"
    resumed = await operations.get(tenant_id=_TENANT, ingestion_id=task_id)
    assert resumed["status"] == initial["status"]
    assert temporal.paused == temporal.resumed == []


@pytest.mark.asyncio
async def test_native_pause_cannot_hide_a_concurrent_ingestion_completion(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources)

    async def completed_during_lookup(*_args: object) -> str:
        await control.tasks.finalize(
            task_id, IngestionTaskState.COMPLETED, summary={"stage": "COMPLETED"}
        )
        return "paused"

    with patch.object(temporal, "execution_status", side_effect=completed_during_lookup):
        view = await _operations(service_resources, _Clock()).get(
            tenant_id=_TENANT, ingestion_id=task_id
        )

    assert view["status"] == "succeeded"
    assert view["finished_at"] is not None


@pytest.mark.asyncio
async def test_a_run_deleted_while_its_workflow_is_looked_up_counts_as_over(
    service_resources: _Resources,
) -> None:
    service, control, temporal = service_resources
    task_id = await _start(service_resources)

    async def purged_during_lookup(*_args: object) -> str:
        await control.connection_records.purge(
            tenant_id=_TENANT, connection_id="harborrag-workspace"
        )
        return "running"

    with patch.object(temporal, "execution_status", side_effect=purged_during_lookup):
        assert await service.settle_if_ended(task_id) is True

    assert await control.tasks.get(task_id) is None


@pytest.mark.asyncio
async def test_native_unpause_does_not_clear_a_cooperative_ingestion_pause(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources, IngestionTaskState.PAUSED)
    temporal.statuses[task_id] = "running"

    view = await _operations(service_resources, _Clock()).get(
        tenant_id=_TENANT, ingestion_id=task_id
    )

    assert view["status"] == "paused"


@pytest.mark.asyncio
async def test_get_settles_a_workflow_terminated_outside_harborrag(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources)
    temporal.statuses[task_id] = "terminated"

    view = await _operations(service_resources, _Clock()).get(
        tenant_id=_TENANT, ingestion_id=task_id
    )

    assert view["status"] == "cancelled"
    assert view["finished_at"] is not None
    assert view["error_category"] == "workflow_terminated"
    stored = await control.tasks.get(task_id)
    assert stored is not None
    assert stored.status is IngestionTaskState.CANCELLED
    assert stored.completed_at == view["finished_at"]


@pytest.mark.asyncio
async def test_get_does_not_settle_another_tenants_run(service_resources: _Resources) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources)
    temporal.statuses[task_id] = "terminated"
    with patch.object(temporal, "execution_status", wraps=temporal.execution_status) as lookup:
        with pytest.raises(IngestionNotFoundError):
            await _operations(service_resources, _Clock()).get(
                tenant_id="OTHER", ingestion_id=task_id
            )
        lookup.assert_not_awaited()
    stored = await control.tasks.get(task_id)
    assert stored is not None and stored.status is IngestionTaskState.RUNNING


@pytest.mark.asyncio
async def test_get_retries_after_an_outage_and_skips_a_settled_run(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources)
    operations = _operations(service_resources, _Clock())
    temporal.statuses[task_id] = WorkflowOperationError("unavailable")

    with patch.object(temporal, "execution_status", wraps=temporal.execution_status) as lookup:
        active = await operations.get(tenant_id=_TENANT, ingestion_id=task_id)
        assert active["status"] == "running"
        assert active["finished_at"] is None

        temporal.statuses[task_id] = "terminated"
        settled = await operations.get(tenant_id=_TENANT, ingestion_id=task_id)
        repeated = await operations.get(tenant_id=_TENANT, ingestion_id=task_id)
        assert lookup.await_count == 2

    assert settled["status"] == repeated["status"] == "cancelled"
    assert settled["finished_at"] == repeated["finished_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [None, "invalid"])
async def test_document_pages_leave_an_externally_terminated_run_untouched(
    service_resources: _Resources, cursor: str | None
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources)
    temporal.statuses[task_id] = "terminated"
    operations = _operations(service_resources, _Clock())

    with patch.object(temporal, "execution_status", wraps=temporal.execution_status) as lookup:
        page = operations.documents(
            tenant_id=_TENANT, ingestion_id=task_id, status="all", cursor=cursor, limit=10
        )
        if cursor is None:
            assert await page == {"items": [], "next_cursor": None}
        else:
            with pytest.raises(IngestionCursorError):
                await page
        lookup.assert_not_awaited()

    stored = await control.tasks.get(task_id)
    assert stored is not None and stored.status is IngestionTaskState.RUNNING
    assert stored.completed_at is None


@pytest.mark.asyncio
async def test_pause_on_a_running_run_answers_with_the_paused_run(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources)
    clock = _Clock()

    async def pause_takes_effect() -> None:
        await control.tasks.transition(task_id, IngestionTaskState.PAUSED)

    clock.on_wait = pause_takes_effect

    with patch.object(temporal, "execution_status", wraps=temporal.execution_status) as lookup:
        view = await _operations(service_resources, clock).act(
            tenant_id=_TENANT, ingestion_id=task_id, action="pause", actor="u_alex"
        )
        assert lookup.await_count == 1

    assert view["status"] == "paused"
    assert view["ingestion_id"] == task_id
    assert temporal.paused == [task_id]
    assert clock.waits == [0.5]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [IngestionTaskState.PENDING, IngestionTaskState.RUNNING])
async def test_pause_on_a_run_already_paused_in_temporal_is_refused_without_a_signal(
    service_resources: _Resources, state: IngestionTaskState
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources, state)
    temporal.statuses[task_id] = "paused"
    clock = _Clock()

    with pytest.raises(IngestionAlreadyPausedError) as raised:
        await _operations(service_resources, clock).act(
            tenant_id=_TENANT, ingestion_id=task_id, action="pause", actor="u_alex"
        )

    assert raised.value.error_code == "invalid_state"
    assert temporal.paused == clock.waits == []
    stored = await control.tasks.get(task_id)
    assert stored is not None and stored.status is state


@pytest.mark.asyncio
async def test_pause_is_still_sent_when_the_workflow_status_is_unavailable(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources)
    temporal.statuses[task_id] = WorkflowOperationError("describe failed")

    await _operations(service_resources, _Clock()).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="pause", actor="u_alex"
    )

    assert temporal.paused == [task_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "cancel"])
async def test_an_action_that_never_lands_answers_with_the_current_run_after_its_wait(
    service_resources: _Resources, action: ControlAction
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources)
    clock = _Clock()

    with patch.object(temporal, "execution_status", wraps=temporal.execution_status) as lookup:
        view = await _operations(service_resources, clock).act(
            tenant_id=_TENANT, ingestion_id=task_id, action=action, actor="u_alex"
        )
        assert lookup.await_count == 1

    assert view["status"] == "running"
    assert sum(clock.waits) == ACTION_WAIT_SECONDS[action]
    assert set(clock.waits) == {0.5}


@pytest.mark.asyncio
async def test_resume_on_a_paused_run_answers_with_the_running_run(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources, IngestionTaskState.PAUSED)
    clock = _Clock()

    async def resume_takes_effect() -> None:
        await control.tasks.transition(task_id, IngestionTaskState.RUNNING)

    clock.on_wait = resume_takes_effect

    with patch.object(temporal, "execution_status", wraps=temporal.execution_status) as lookup:
        view = await _operations(service_resources, clock).act(
            tenant_id=_TENANT, ingestion_id=task_id, action="resume", actor="u_alex"
        )
        lookup.assert_not_awaited()

    assert view["status"] == "running"
    assert temporal.resumed == [task_id]


@pytest.mark.asyncio
async def test_resume_on_a_running_run_takes_back_a_pause_it_has_not_applied(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources)
    temporal.get_status = AsyncMock(  # type: ignore[attr-defined]
        return_value=IngestionExecutionStatus(
            task_id=task_id, status="PAUSED", paused=True, cancel_requested=False
        )
    )

    view = await _operations(service_resources, _Clock()).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="resume", actor="u_alex"
    )

    assert view["status"] == "running"
    assert temporal.resumed == [task_id]


@pytest.mark.asyncio
async def test_resume_on_a_queued_run_paused_in_temporal_answers_with_the_running_run(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources, IngestionTaskState.PENDING)
    temporal.statuses[task_id] = "paused"
    temporal.get_status = AsyncMock(  # type: ignore[attr-defined]
        return_value=IngestionExecutionStatus(
            task_id=task_id, status="PAUSED", paused=True, cancel_requested=False
        )
    )
    clock = _Clock()

    async def run_starts() -> None:
        await control.tasks.transition(task_id, IngestionTaskState.RUNNING)

    clock.on_wait = run_starts

    view = await _operations(service_resources, clock).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="resume", actor="u_alex"
    )

    assert view["status"] == "running"
    assert temporal.resumed == [task_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "status"),
    [(IngestionTaskState.PENDING, "queued"), (IngestionTaskState.RUNNING, "running")],
)
async def test_resume_on_an_active_run_without_a_pending_pause_is_an_invalid_state(
    service_resources: _Resources, state: IngestionTaskState, status: str
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources, state)
    temporal.get_status = AsyncMock(  # type: ignore[attr-defined]
        return_value=IngestionExecutionStatus(
            task_id=task_id, status="RUNNING", paused=False, cancel_requested=False
        )
    )

    with pytest.raises(IngestionActionStateError, match=f"that is {status}$") as raised:
        await _operations(service_resources, _Clock()).act(
            tenant_id=_TENANT, ingestion_id=task_id, action="resume", actor="u_alex"
        )

    assert raised.value.error_code == "invalid_state"
    assert temporal.resumed == []
    stored = await control.tasks.get(task_id)
    assert stored is not None and stored.status is state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "state"),
    [
        ("pause", IngestionTaskState.PAUSED),
        ("cancel", IngestionTaskState.CANCELLED),
    ],
)
async def test_an_action_outside_the_state_table_is_a_conflict_and_changes_nothing(
    service_resources: _Resources, action: ControlAction, state: IngestionTaskState
) -> None:
    _, control, temporal = service_resources
    task_id = await _start(service_resources, state)
    if state is IngestionTaskState.CANCELLED:
        await control.tasks.transition(task_id, state)

    with pytest.raises(IngestionActionStateError) as raised:
        await _operations(service_resources, _Clock()).act(
            tenant_id=_TENANT,
            ingestion_id=task_id,
            action=action,
            actor="u_alex",
        )

    assert raised.value.error_code == "invalid_state"
    assert (temporal.paused, temporal.resumed, temporal.cancelled) == ([], [], [])
    stored = await control.tasks.get(task_id)
    assert stored is not None and stored.status is state


@pytest.mark.asyncio
async def test_cancelling_a_run_whose_workflow_was_terminated_records_the_cancellation(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources)
    temporal.statuses[task_id] = "terminated"

    view = await _operations(service_resources, _Clock()).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    assert view["finished_at"] is not None


@pytest.mark.parametrize("state", [IngestionTaskState.RUNNING, IngestionTaskState.PAUSED])
@pytest.mark.parametrize(
    ("error", "category"),
    [
        (WorkflowNotFoundError("task not found"), "workflow_not_found"),
        (WorkflowNotRunningError("the task already finished"), "workflow_closed"),
    ],
    ids=["gone", "closed"],
)
@pytest.mark.asyncio
async def test_cancelling_a_started_run_whose_workflow_is_gone_records_the_cancellation(
    service_resources: _Resources,
    state: IngestionTaskState,
    error: WorkflowOperationError,
    category: str,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources, state)
    temporal.statuses[task_id] = error

    view = await _operations(service_resources, _Clock()).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    assert view["finished_at"] is not None
    assert view["error_category"] == category


@pytest.mark.asyncio
async def test_cancelling_a_queued_run_whose_started_workflow_is_gone_records_the_cancellation(
    service_resources: _Resources,
) -> None:
    task_id = await _start(service_resources, IngestionTaskState.PENDING)
    service_resources[2].statuses[task_id] = WorkflowNotFoundError("task not found")

    view = await _operations(service_resources, _Clock()).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    assert view["error_category"] == "workflow_not_found"


async def _queue_unstarted(resources: _Resources) -> str:
    """Register a run whose workflow start never reached Temporal, leaving it unclaimed and
    queued for recovery.

    The failure happens before the start call is attempted (the client never connects), so
    the row's submission claim is released immediately, unlike a failure from the start call
    itself -- which is ambiguous and keeps its claim until it goes stale.
    """
    service, control, temporal = resources
    unavailable = RuntimeConnectionError("Could not connect to Temporal gRPC frontend")
    with patch.object(service, "_client_provider", AsyncMock(side_effect=unavailable)):
        accepted = await service.submit(public_ingestion_command(), idempotency_key=None)
    assert accepted["status"] == "PENDING"
    (task,) = await control.tasks.pending_submissions()
    temporal.statuses[task.task_id] = WorkflowNotFoundError("task not found")
    return task.task_id


@pytest.mark.asyncio
async def test_cancelling_a_queued_run_that_was_never_started_records_the_cancellation(
    service_resources: _Resources,
) -> None:
    service, control, temporal = service_resources
    task_id = await _queue_unstarted(service_resources)
    clock = _Clock()

    view = await _operations(service_resources, clock).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    assert view["finished_at"] is not None
    assert clock.waits == []
    stored = await control.tasks.get(task_id)
    assert stored is not None and "submission_state" not in stored.summary
    assert await service.recover_pending_submissions() == 0
    assert temporal.started == []


@pytest.mark.asyncio
async def test_cancelling_a_queued_run_whose_claim_recovery_still_holds_records_the_cancellation(
    service_resources: _Resources,
) -> None:
    service, control, temporal = service_resources
    task_id = await _queue_unstarted(service_resources)
    claim = await control.tasks.claim_submission(task_id)
    assert claim is not None

    view = await _operations(service_resources, _Clock()).act(
        tenant_id=_TENANT, ingestion_id=task_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    stored = await control.tasks.get(task_id)
    assert stored is not None and stored.status is IngestionTaskState.CANCELLED
    assert await service.recover_pending_submissions() == 0
    assert temporal.started == []


@pytest.mark.asyncio
async def test_an_action_on_a_run_of_another_tenant_is_not_found(
    service_resources: _Resources,
) -> None:
    from harborrag_core.contracts.errors import IngestionNotFoundError

    task_id = await _start(service_resources)

    with pytest.raises(IngestionNotFoundError):
        await _operations(service_resources, _Clock()).act(
            tenant_id="globex", ingestion_id=task_id, action="pause", actor="u_alex"
        )


@pytest.mark.asyncio
async def test_retry_failures_starts_a_new_run_and_records_who_asked(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources)
    await _finish_with_failures(service_resources, task_id, IngestionTaskState.FAILED, 2)

    with patch.object(temporal, "execution_status", wraps=temporal.execution_status) as lookup:
        view = await _operations(service_resources, _Clock()).retry_failures(
            tenant_id=_TENANT,
            ingestion_id=task_id,
            actor="key_1",
            actor_type="api_key",
            document_ids=[],
        )
        lookup.assert_not_awaited()

    assert view["ingestion_id"] != task_id
    assert view["status"] == "queued"
    assert view["triggered_by"] == {"principal_type": "api_key", "principal_id": "key_1"}
    assert len(temporal.retries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [IngestionTaskState.RUNNING, IngestionTaskState.PAUSED])
async def test_retry_failures_on_an_active_run_is_a_conflict(
    service_resources: _Resources, state: IngestionTaskState
) -> None:
    task_id = await _start(service_resources, state)

    with pytest.raises(IngestionActionStateError):
        await _operations(service_resources, _Clock()).retry_failures(
            tenant_id=_TENANT,
            ingestion_id=task_id,
            actor="u_alex",
            actor_type="user",
            document_ids=[],
        )


@pytest.mark.asyncio
async def test_retry_failures_on_a_run_without_failures_is_a_conflict(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    task_id = await _start(service_resources)
    await _finish_with_failures(service_resources, task_id, IngestionTaskState.COMPLETED, 0)

    with pytest.raises(IngestionActionStateError):
        await _operations(service_resources, _Clock()).retry_failures(
            tenant_id=_TENANT,
            ingestion_id=task_id,
            actor="u_alex",
            actor_type="user",
            document_ids=[],
        )

    assert temporal.retries == []


async def _retry_run(
    resources: _Resources, state: IngestionTaskState = IngestionTaskState.RUNNING
) -> str:
    """Start, fail and retry a run; return the retry run, moved to ``state``."""
    _, control, _ = resources
    task_id = await _start(resources)
    await _finish_with_failures(resources, task_id, IngestionTaskState.FAILED, 2)
    retry = await _operations(resources, _Clock()).retry_failures(
        tenant_id=_TENANT, ingestion_id=task_id, actor="u_alex", actor_type="user", document_ids=[]
    )
    retry_id = str(retry["ingestion_id"])
    if state is not IngestionTaskState.PENDING:
        await control.tasks.transition(retry_id, IngestionTaskState.RUNNING)
    if state is IngestionTaskState.PAUSED:
        await control.tasks.transition(retry_id, IngestionTaskState.PAUSED)
    return retry_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "state", "wording"),
    [
        ("pause", IngestionTaskState.RUNNING, "retry runs cannot be paused"),
        ("resume", IngestionTaskState.PAUSED, "retry runs cannot be resumed"),
    ],
)
async def test_pausing_or_resuming_a_retry_run_is_a_conflict_and_changes_nothing(
    service_resources: _Resources, action: ControlAction, state: IngestionTaskState, wording: str
) -> None:
    _, control, temporal = service_resources
    retry_id = await _retry_run(service_resources, state)

    with pytest.raises(IngestionActionStateError) as raised:
        await _operations(service_resources, _Clock()).act(
            tenant_id=_TENANT,
            ingestion_id=retry_id,
            action=action,
            actor="u_alex",
        )

    assert raised.value.error_code == "invalid_state"
    assert wording in str(raised.value)
    assert (temporal.paused, temporal.resumed) == ([], [])
    stored = await control.tasks.get(retry_id)
    assert stored is not None and stored.status is state


@pytest.mark.asyncio
async def test_cancelling_a_running_retry_run_cancels_its_retry_workflow(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    retry_id = await _retry_run(service_resources)
    clock = _Clock()

    async def workflow_records_the_cancellation() -> None:
        await control.tasks.transition(retry_id, IngestionTaskState.CANCELLED)

    clock.on_wait = workflow_records_the_cancellation

    view = await _operations(service_resources, clock).act(
        tenant_id=_TENANT, ingestion_id=retry_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    assert view["workflow_id"] == f"harborrag-retry:{retry_id}"
    assert temporal.cancelled_retries == [retry_id]
    assert temporal.cancelled == []


@pytest.mark.asyncio
async def test_cancelling_a_retry_run_whose_workflow_is_gone_records_the_cancellation(
    service_resources: _Resources,
) -> None:
    _, _, temporal = service_resources
    retry_id = await _retry_run(service_resources)
    temporal.retry_statuses[retry_id] = WorkflowNotFoundError("task not found")

    view = await _operations(service_resources, _Clock()).act(
        tenant_id=_TENANT, ingestion_id=retry_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    assert view["finished_at"] is not None
    assert view["error_category"] == "workflow_not_found"


@pytest.mark.asyncio
async def test_a_retry_run_whose_workflow_was_terminated_is_settled(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    retry_id = await _retry_run(service_resources)
    temporal.retry_statuses[retry_id] = "terminated"

    view = await _operations(service_resources, _Clock()).get(
        tenant_id=_TENANT, ingestion_id=retry_id
    )
    assert view["status"] == "cancelled"

    stored = await control.tasks.get(retry_id)
    assert stored is not None and stored.status is IngestionTaskState.CANCELLED
    assert stored.summary["error_code"] == "workflow_terminated"


@pytest.mark.asyncio
async def test_refused_resume_does_not_settle_terminated_retry_before_cancel_audit(
    service_resources: _Resources,
) -> None:
    _, control, temporal = service_resources
    retry_id = await _retry_run(service_resources)
    temporal.retry_statuses[retry_id] = "terminated"
    operations = _operations(service_resources, _Clock())

    with pytest.raises(IngestionActionStateError, match="retry runs cannot be resumed"):
        await operations.act(
            tenant_id=_TENANT, ingestion_id=retry_id, action="resume", actor="u_alex"
        )

    stored = await control.tasks.get(retry_id)
    assert stored is not None and stored.status is IngestionTaskState.RUNNING

    view = await operations.act(
        tenant_id=_TENANT, ingestion_id=retry_id, action="cancel", actor="u_alex"
    )

    assert view["status"] == "cancelled"
    events = await control.task_events.list_events(retry_id)
    control_events = [event for event in events if event.name == f"task.{retry_id}.control"]
    assert [event.payload for event in control_events] == [{"action": "cancel", "actor": "u_alex"}]


@pytest.mark.asyncio
async def test_a_connection_whose_only_active_run_is_a_terminated_retry_run_starts_again(
    service_resources: _Resources, tmp_path: Path
) -> None:
    service, control, temporal = service_resources
    retry_id = await _retry_run(service_resources)
    temporal.retry_statuses[retry_id] = "terminated"
    registry = IngestionTaskRegistry(control)
    active = await registry.active_for_connection(tenant_id=_TENANT, connection_id=_SOURCE_KEY)
    assert active is not None and active.task_id == retry_id
    connections = await _connection_service(service, registry, tmp_path)

    view = await connections.sync(_CONNECTION, actor="u_alex")

    assert view["ingestion_id"] != retry_id
    assert view["status"] == "queued"
    stored = await control.tasks.get(retry_id)
    assert stored is not None and stored.status is IngestionTaskState.CANCELLED


async def _older_sync_behind_terminated_retries(
    resources: _Resources, tmp_path: Path, retries: int
) -> tuple[ConnectionService, str]:
    """A RUNNING sync with ``retries`` newer retry runs whose workflows were terminated."""
    service, control, temporal = resources
    original = await _start(resources)
    await _finish_with_failures(resources, original, IngestionTaskState.FAILED, 2)
    sync = await _start(resources)
    for _ in range(retries):
        retry = await _operations(resources, _Clock()).retry_failures(
            tenant_id=_TENANT, ingestion_id=original, actor="u", actor_type="user", document_ids=[]
        )
        retry_id = str(retry["ingestion_id"])
        await control.tasks.transition(retry_id, IngestionTaskState.RUNNING)
        temporal.retry_statuses[retry_id] = "terminated"
    registry = IngestionTaskRegistry(control)
    active = await registry.active_for_connection(tenant_id=_TENANT, connection_id=_SOURCE_KEY)
    assert active is not None and active.task_id != sync
    return await _connection_service(service, registry, tmp_path), sync


@pytest.mark.asyncio
async def test_a_settled_retry_run_does_not_hide_an_older_running_sync(
    service_resources: _Resources, tmp_path: Path
) -> None:
    connections, sync = await _older_sync_behind_terminated_retries(
        service_resources, tmp_path, retries=1
    )

    busy = await connections.connection_busy(_TENANT, _SOURCE_KEY)
    with pytest.raises(HarborAlreadyRunningError) as refused:
        await connections.delete(_CONNECTION, actor="u_alex")
    await connections.aclose()

    assert busy is True
    assert refused.value.details == {"ingestion_id": sync}


@pytest.mark.asyncio
async def test_two_settled_retry_runs_do_not_let_a_sync_start_beside_an_older_one(
    service_resources: _Resources, tmp_path: Path
) -> None:
    connections, sync = await _older_sync_behind_terminated_retries(
        service_resources, tmp_path, retries=2
    )

    with pytest.raises(HarborAlreadyRunningError) as refused:
        await connections.sync(_CONNECTION, actor="u_alex")

    assert refused.value.details == {"ingestion_id": sync}


_SOURCE_KEY = "harborrag-workspace"
_CONNECTION = ConnectionKey(tenant_id=_TENANT, project_id="default", connection_id=_SOURCE_KEY)


async def _connection_service(
    ingestions: IngestionApplicationService, runs: IngestionTaskRegistry, tmp_path: Path
) -> ConnectionService:
    """A connection service over the real ingestion service and run registry."""
    plane = fake_control_plane(
        [Project(id="default", name="Default", collection="default", tenant_id=_TENANT)],
        FakeSecrets(),
    )
    await plane.connections.put(
        ConnectionBuilder.for_new(
            tenant_id=_TENANT, project_id="default", connection_id=_SOURCE_KEY
        )
        .source_type("local")
        .source_key(_SOURCE_KEY)
        .config({"source_path": str(tmp_path)})
        .build()
    )

    async def provide_runs() -> IngestionTaskRegistry:
        return runs

    return ConnectionService(
        control_plane=lambda: plane,
        runs=provide_runs,
        ingestions=ingestions,
        removal=lambda: None,  # type: ignore[arg-type,return-value]
        destination_policy=DestinationPolicy(),
        instance_id="test",
        settings=RuntimeSettings(),
    )
