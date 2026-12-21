"""Regressions for submission-claim ambiguity: a start that reached Temporal before failing
must keep its claim across reclaim, retry registration and cancellation, even when a later
attempt on the same row never calls Temporal at all.
"""

from __future__ import annotations

import pytest

from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_core.contracts.errors import HarborConnectionError
from harborrag_core.ingestion import IngestionTaskState, TaskDocumentResult
from harborrag_runtime.application.ingestion.service import IngestionApplicationService
from harborrag_runtime.errors import (
    RuntimeConnectionError,
    WorkflowOperationError,
    WorkflowServiceUnavailableError,
    WorkflowSubmissionError,
)
from harborrag_runtime.temporal.identity import RuntimeWorkflowRef
from harborrag_runtime.temporal.schemas import SourceIngestionInput

from ..application_fixtures import FakeTemporalClient
from ..application_fixtures import public_ingestion_command as _command
from ..application_fixtures import service_resources as service_resources
from .test_public_ingestion_service import _expire_claim, _unsubmitted_task

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_reclaimed_row_keeps_earlier_ambiguity_when_this_attempt_never_calls_start(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """Regression: a row reclaimed from an earlier ambiguous start must not lose that
    ambiguity just because this pass's own attempt fails before it ever calls Temporal.
    """
    service, control, temporal = service_resources

    async def ambiguous_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raise WorkflowSubmissionError("deadline exceeded after the request was sent")

    temporal.start_ingestion = ambiguous_start  # type: ignore[method-assign]
    accepted = await service.submit(_command(), idempotency_key="reclaim-ambiguity")
    task_id = str(accepted["task_id"])
    first_attempt = await control.tasks.get(task_id)
    assert first_attempt is not None
    assert first_attempt.summary["submission_state"] == "submitting"

    await _expire_claim(control, task_id)

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    service._client_provider = unreachable  # type: ignore[method-assign]

    second = await service.submit(_command(), idempotency_key="reclaim-ambiguity")

    assert second["task_id"] == task_id
    still_claimed = await control.tasks.get(task_id)
    assert still_claimed is not None
    assert still_claimed.status is IngestionTaskState.PENDING
    assert still_claimed.summary["submission_state"] == "submitting"


@pytest.mark.asyncio
async def test_recovery_reclaim_keeps_earlier_ambiguity_when_its_own_attempt_never_calls_start(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """Same regression as the inline path, for the outbox's own reclaim."""
    service, control, temporal = service_resources

    async def ambiguous_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raise WorkflowSubmissionError("deadline exceeded after the request was sent")

    temporal.start_ingestion = ambiguous_start  # type: ignore[method-assign]
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await _expire_claim(control, task_id)

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    service._client_provider = unreachable  # type: ignore[method-assign]

    recovered = await service.recover_pending_submissions()

    assert recovered == 0
    still_claimed = await control.tasks.get(task_id)
    assert still_claimed is not None
    assert still_claimed.status is IngestionTaskState.PENDING
    assert still_claimed.summary["submission_state"] == "submitting"


@pytest.mark.asyncio
async def test_cancel_translates_a_connection_failure_from_the_workflow_service(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A submitted run has a real workflow to ask Temporal about, so cancel must reach the
    client provider; a connection failure there must surface as the documented
    ``HarborConnectionError``, not the raw ``RuntimeConnectionError``.
    """
    service, control, temporal = service_resources
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    assert temporal.started, "the inline submit must have reached Temporal"

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    service._client_provider = unreachable  # type: ignore[method-assign]

    with pytest.raises(HarborConnectionError):
        await service.cancel(task_id)

    task = await control.tasks.get(task_id)
    assert task is not None
    assert task.status is not IngestionTaskState.CANCELLED


async def _failed_task_with_retryable_document(
    service: IngestionApplicationService, control: IngestionControlPlaneDatabase
) -> str:
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)
    await control.tasks.record_document_result(
        TaskDocumentResult(
            task_id=task_id,
            document_id="document:retryable",
            status="failed",
            result={
                "safe_error_code": "vector_write_failed",
                "failure_stage": "WriteVectorProjection",
                "retryable": True,
            },
        )
    )
    await control.tasks.finalize(
        task_id,
        IngestionTaskState.FAILED,
        summary={"stage": "COMPLETED", "failed": 1},
    )
    return task_id


@pytest.mark.asyncio
async def test_retry_failures_is_accepted_and_keeps_its_claim_when_the_start_is_ambiguous(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """The retry run is durably queued, so it is answered as accepted, not 503. Its claim
    survives a start failure that may have reached Temporal: recovery decides its fate.
    """
    service, control, temporal = service_resources
    task_id = await _failed_task_with_retryable_document(service, control)

    async def ambiguous_start(request: object) -> object:
        raise WorkflowSubmissionError("deadline exceeded after the request was sent")

    temporal.start_retry_failures = ambiguous_start  # type: ignore[method-assign]

    retry = await service.retry_failures(task_id=task_id, document_ids=[])

    assert retry["retry_task_id"] == "00000000-0000-4000-8000-000000000002"
    retry_task = await control.tasks.get("00000000-0000-4000-8000-000000000002")
    assert retry_task is not None
    assert retry_task.status is IngestionTaskState.PENDING
    assert retry_task.summary["submission_state"] == "submitting"


@pytest.mark.asyncio
async def test_retry_failures_is_accepted_and_releases_its_claim_when_the_client_cannot_connect(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A cold client failure happens before any call reaches Temporal, so nothing is
    ambiguous: the run is accepted, the claim is released and recovery may retry at once.
    """
    service, control, _temporal = service_resources
    task_id = await _failed_task_with_retryable_document(service, control)

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    service._client_provider = unreachable  # type: ignore[method-assign]

    retry = await service.retry_failures(task_id=task_id, document_ids=[])

    assert retry["retry_task_id"] == "00000000-0000-4000-8000-000000000002"
    retry_task = await control.tasks.get("00000000-0000-4000-8000-000000000002")
    assert retry_task is not None
    assert retry_task.status is IngestionTaskState.PENDING
    assert retry_task.summary.get("submission_state") is None


@pytest.mark.asyncio
async def test_retry_failures_returns_accepted_even_when_confirmation_write_fails(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A workflow that already started must not turn into an error response just because
    marking it ``submitted`` failed to persist; a stale claim lets recovery confirm it later.
    """
    service, control, temporal = service_resources
    task_id = await _failed_task_with_retryable_document(service, control)
    real_store = await service._task_store_provider()

    class _FlakyStore:
        def __getattr__(self, name: str) -> object:
            return getattr(real_store, name)

        async def update_summary(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("control-plane write failed")

    async def flaky_store() -> _FlakyStore:
        return _FlakyStore()

    service._task_store_provider = flaky_store  # type: ignore[method-assign,assignment]

    retry = await service.retry_failures(task_id=task_id, document_ids=[])

    assert retry["retry_task_id"] == "00000000-0000-4000-8000-000000000002"
    assert temporal.retries, "the workflow must have started despite the write failure"


@pytest.mark.asyncio
async def test_retry_failures_refuses_to_start_a_row_recovery_already_failed(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A race window: recovery can fail a freshly registered retry row as unsubmitted past
    the timeout before this call ever claims it. A lost claim must not start a workflow
    against a row that may already be FAILED.
    """
    service, control, temporal = service_resources
    task_id = await _failed_task_with_retryable_document(service, control)
    store = await service._task_store_provider()
    real_claim_submission = store.claim_submission
    service._settings.ingestion_submission_timeout_seconds = 0.0  # type: ignore[attr-defined]

    async def claim_after_recovery_steals_it(target_task_id: str) -> str | None:
        await service.recover_pending_submissions()
        return await real_claim_submission(target_task_id)

    store.claim_submission = claim_after_recovery_steals_it  # type: ignore[method-assign]

    with pytest.raises(HarborConnectionError):
        await service.retry_failures(task_id=task_id, document_ids=[])

    assert temporal.retries == []
    retry_task = await control.tasks.get("00000000-0000-4000-8000-000000000002")
    assert retry_task is not None
    assert retry_task.status is IngestionTaskState.FAILED


async def _unavailable_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
    raise WorkflowServiceUnavailableError("Could not start ingestion task")


@pytest.mark.asyncio
async def test_cancel_of_a_queued_run_succeeds_while_an_ambiguous_start_holds_its_claim(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """HARBORRAG-1526: Temporal stops while the API runs, so the start call itself fails and
    keeps its claim. Cancelling that queued run must depend neither on Temporal nor the claim.
    """
    service, control, temporal = service_resources

    async def ambiguous_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raise WorkflowSubmissionError("deadline exceeded after the request was sent")

    temporal.start_ingestion = ambiguous_start  # type: ignore[method-assign]
    task_id = str((await service.submit(_command(), idempotency_key=None))["task_id"])
    temporal.statuses[task_id] = WorkflowOperationError("Could not request graceful cancellation")

    result = await service.cancel(task_id, actor="ops@example.com")

    assert result["status"] == "CANCELLED"
    task = await control.tasks.get(task_id)
    assert task is not None
    assert task.status is IngestionTaskState.CANCELLED
    assert task.summary["error_code"] == "workflow_not_found"
    assert temporal.cancelled == []


@pytest.mark.asyncio
async def test_submit_releases_its_claim_when_the_workflow_service_is_unavailable(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    temporal.start_ingestion = _unavailable_start  # type: ignore[method-assign]

    accepted = await service.submit(_command(), idempotency_key=None)

    assert accepted["status"] == "PENDING"
    task = await control.tasks.get(str(accepted["task_id"]))
    assert task is not None
    assert task.status is IngestionTaskState.PENDING
    assert task.summary.get("submission_state") is None


@pytest.mark.asyncio
async def test_a_run_whose_start_was_unavailable_starts_on_the_next_pass_once_temporal_is_back(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """HARBORRAG-1526 reported a ~5 minute wait for a stale claim after Temporal came back."""
    service, _control, temporal = service_resources
    temporal.start_ingestion = _unavailable_start  # type: ignore[method-assign]
    task_id = str((await service.submit(_command(), idempotency_key=None))["task_id"])
    del temporal.start_ingestion

    recovered = await service.recover_pending_submissions()

    assert recovered == 1
    assert [source.task_id for source in temporal.started] == [task_id]


@pytest.mark.asyncio
async def test_recovery_releases_an_unavailable_start_so_the_timeout_can_fail_the_run(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    task_id = await _unsubmitted_task(service, temporal)
    temporal.start_ingestion = _unavailable_start  # type: ignore[method-assign]

    assert await service.recover_pending_submissions() == 0
    released = await control.tasks.get(task_id)
    assert released is not None
    assert released.summary.get("submission_state") is None

    service._settings.ingestion_submission_timeout_seconds = 0.0  # type: ignore[attr-defined]
    assert await service.recover_pending_submissions() == 0

    failed = await control.tasks.get(task_id)
    assert failed is not None
    assert failed.status is IngestionTaskState.FAILED
    assert failed.summary["error_code"] == "dependency_unavailable"
    assert temporal.started == []


@pytest.mark.asyncio
async def test_recovery_stops_starting_runs_for_the_pass_once_the_service_is_unavailable(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """Each unavailable start spends the client's whole retry window, so one pass over many
    queued runs must not try them all in turn.
    """
    service, _control, temporal = service_resources

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    original_provider = service._client_provider
    service._client_provider = unreachable  # type: ignore[method-assign]
    await service.submit(_command(marker="one"), idempotency_key=None)
    await service.submit(_command(marker="two"), idempotency_key=None)
    service._client_provider = original_provider  # type: ignore[method-assign]
    attempts: list[str] = []

    async def counted_unavailable_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        attempts.append(source.task_id)
        raise WorkflowServiceUnavailableError("Could not start ingestion task")

    temporal.start_ingestion = counted_unavailable_start  # type: ignore[method-assign]

    assert await service.recover_pending_submissions() == 0
    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_submit_is_accepted_when_the_submitted_confirmation_cannot_be_written(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """The workflow already started; a failed ``submitted`` write must not become a 500."""
    service, _control, temporal = service_resources
    real_store = await service._task_store_provider()

    class _FlakyStore:
        def __getattr__(self, name: str) -> object:
            return getattr(real_store, name)

        async def update_summary(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("control-plane write failed")

    async def flaky_store() -> _FlakyStore:
        return _FlakyStore()

    service._task_store_provider = flaky_store  # type: ignore[method-assign,assignment]

    accepted = await service.submit(_command(), idempotency_key=None)

    assert accepted["status"] == "PENDING"
    assert temporal.started, "the workflow must have started despite the write failure"
