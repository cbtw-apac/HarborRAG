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
from harborrag_runtime.errors import RuntimeConnectionError, WorkflowSubmissionError
from harborrag_runtime.temporal.identity import RuntimeWorkflowRef
from harborrag_runtime.temporal.schemas import SourceIngestionInput

from ..application_fixtures import FakeTemporalClient
from ..application_fixtures import public_ingestion_command as _command
from ..application_fixtures import service_resources as service_resources
from .test_public_ingestion_service import _expire_claim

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
async def test_retry_failures_keeps_its_claim_when_the_start_is_ambiguous(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A retry row claimed before the start call must survive a start failure that reached
    Temporal: the workflow may already exist, so recovery, not this failure, decides its fate.
    """
    service, control, temporal = service_resources
    task_id = await _failed_task_with_retryable_document(service, control)

    async def ambiguous_start(request: object) -> object:
        raise WorkflowSubmissionError("deadline exceeded after the request was sent")

    temporal.start_retry_failures = ambiguous_start  # type: ignore[method-assign]

    with pytest.raises(HarborConnectionError):
        await service.retry_failures(task_id=task_id, document_ids=[])

    retry_task = await control.tasks.get("00000000-0000-4000-8000-000000000002")
    assert retry_task is not None
    assert retry_task.status is IngestionTaskState.PENDING
    assert retry_task.summary["submission_state"] == "submitting"


@pytest.mark.asyncio
async def test_retry_failures_releases_its_claim_when_the_client_cannot_even_connect(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A cold client failure happens before any call reaches Temporal, so nothing is
    ambiguous: the claim is released immediately and recovery may retry at once.
    """
    service, control, _temporal = service_resources
    task_id = await _failed_task_with_retryable_document(service, control)

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    service._client_provider = unreachable  # type: ignore[method-assign]

    with pytest.raises(HarborConnectionError):
        await service.retry_failures(task_id=task_id, document_ids=[])

    retry_task = await control.tasks.get("00000000-0000-4000-8000-000000000002")
    assert retry_task is not None
    assert retry_task.status is IngestionTaskState.PENDING
    assert retry_task.summary.get("submission_state") is None
