"""Durable application-service tests for the public ingestion contract."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_adapters.repositories.database.ingestion_control.task_lifecycle import (
    SUBMISSION_CLAIM_STALE_AFTER,
)
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborConnectionError,
    IngestionActionStateError,
    IngestionAlreadyCompletedError,
    IngestionAlreadyPausedError,
    IngestionIdempotencyConflictError,
)
from harborrag_core.ingestion import IngestionTaskState, TaskDocumentResult
from harborrag_engine.ingestion.presenters import task_id as generate_task_id
from harborrag_engine.ingestion.source.tasks import source_scan_id
from harborrag_runtime.application.ingestion import service as ingestion_service
from harborrag_runtime.application.ingestion.service import IngestionApplicationService
from harborrag_runtime.errors import (
    RuntimeConnectionError,
    WorkflowNotFoundError,
    WorkflowOperationError,
    WorkflowSubmissionError,
)
from harborrag_runtime.execution.task_registry import IngestionTaskRegistry
from harborrag_runtime.temporal.identity import RuntimeWorkflowRef
from harborrag_runtime.temporal.schemas import SourceIngestionInput

from ..application_fixtures import (
    FakeTemporalClient,
)
from ..application_fixtures import (
    public_ingestion_command as _command,
)
from ..application_fixtures import (
    service_resources as service_resources,
)

pytestmark = pytest.mark.unit


def test_generated_task_id_is_uuid4() -> None:
    parsed = UUID(generate_task_id())
    assert parsed.version == 4
    assert parsed.variant == "specified in RFC 4122"


@pytest.mark.asyncio
async def test_idempotency_is_durable_and_submits_temporal_once(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, _control, temporal = service_resources

    first = await service.submit(_command(), idempotency_key="local-001")
    second = await service.submit(_command(), idempotency_key="local-001")

    assert first["task_id"] == second["task_id"]
    assert len(temporal.started) == 1
    with pytest.raises(IngestionIdempotencyConflictError):
        await service.submit(_command(marker="different"), idempotency_key="local-001")


@pytest.mark.asyncio
async def test_submission_timeout_cannot_fail_an_inline_start_in_flight(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """submit() must claim the row before calling start_ingestion: otherwise the submission
    timeout, racing in while the inline start is still in flight, could fail a run whose
    workflow is about to start successfully (and then never reach RUNNING).
    """
    service, control, temporal = service_resources
    original_start = temporal.start_ingestion
    raced_outcome: list[IngestionTaskState | None] = []

    async def start_raced_by_the_timeout(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raced_outcome.append(
            await control.tasks.fail_if_unsubmitted(
                source.task_id,
                summary={"failed_stage": "submission", "error_code": "dependency_unavailable"},
            )
        )
        return await original_start(source)

    temporal.start_ingestion = start_raced_by_the_timeout  # type: ignore[method-assign]

    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])

    assert raced_outcome == [IngestionTaskState.PENDING]
    task = await control.tasks.get(task_id)
    assert task is not None
    assert task.status is IngestionTaskState.PENDING
    assert task.summary["submission_state"] == "submitted"


@pytest.mark.asyncio
async def test_pending_registration_retries_ambiguous_temporal_submission(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    original_start = temporal.start_ingestion
    attempts = 0

    async def flaky_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise WorkflowSubmissionError("temporarily unavailable")
        return await original_start(source)

    temporal.start_ingestion = flaky_start  # type: ignore[method-assign]

    first = await service.submit(_command(), idempotency_key="retryable-submit")
    assert first["status"] == "PENDING"

    pending = await control.tasks.get("00000000-0000-4000-8000-000000000001")
    assert pending is not None
    assert pending.status == IngestionTaskState.PENDING
    # The failed start was ambiguous (it may have already reached Temporal), so its claim
    # stays -- a repeat submit must not retry it itself, only the outbox may, once stale.
    assert pending.summary["submission_state"] == "submitting"

    repeat = await service.submit(_command(), idempotency_key="retryable-submit")
    assert repeat["task_id"] == pending.task_id
    assert temporal.started == []
    still_claimed = await control.tasks.get(pending.task_id)
    assert still_claimed is not None
    assert still_claimed.summary["submission_state"] == "submitting"

    await _expire_claim(control, pending.task_id)
    assert await service.recover_pending_submissions() == 1

    submitted = await control.tasks.get(pending.task_id)
    assert submitted is not None
    assert [source.task_id for source in temporal.started] == [pending.task_id]
    assert submitted.summary["submission_state"] == "submitted"


@pytest.mark.asyncio
async def test_recovery_submits_pending_task_without_client_idempotency_key(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    original_start = temporal.start_ingestion
    attempts = 0

    async def flaky_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise WorkflowSubmissionError("temporarily unavailable")
        return await original_start(source)

    temporal.start_ingestion = flaky_start  # type: ignore[method-assign]

    first = await service.submit(_command(), idempotency_key=None)
    assert first["status"] == "PENDING"

    task_id = "00000000-0000-4000-8000-000000000001"
    await _expire_claim(control, task_id)
    recovered = await service.recover_pending_submissions()
    pending = await control.tasks.get(task_id)

    assert recovered == 1
    assert pending is not None
    assert pending.summary["submission_state"] == "submitted"
    assert [source.task_id for source in temporal.started] == [pending.task_id]


@pytest.mark.asyncio
async def test_submit_is_accepted_when_the_workflow_service_is_unreachable(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A workflow start that fails must not turn a durably-queued run into an error response.

    The failure is ambiguous -- Temporal may have accepted the workflow before the error
    came back -- so the row keeps its submission claim; only the outbox may retry it, once
    the claim goes stale.
    """
    service, control, temporal = service_resources

    async def failing_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raise WorkflowSubmissionError("temporal unreachable")

    temporal.start_ingestion = failing_start  # type: ignore[method-assign]

    accepted = await service.submit(_command(), idempotency_key=None)

    assert accepted["status"] == "PENDING"
    assert accepted["task_id"]
    pending = await control.tasks.get(str(accepted["task_id"]))
    assert pending is not None
    assert pending.status is IngestionTaskState.PENDING
    assert pending.summary["submission_state"] == "submitting"
    assert temporal.started == []


@pytest.mark.asyncio
async def test_inline_ambiguous_start_is_only_retried_once_its_claim_goes_stale(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """Regression for releasing an ambiguous inline start's claim too eagerly: that would let
    the submission timeout fail a run whose workflow may already be starting. The claim must
    survive until it goes stale, and the timeout must not touch a claimed row in the meantime.
    """
    service, control, temporal = service_resources
    original_start = temporal.start_ingestion

    async def failing_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raise WorkflowSubmissionError("deadline exceeded after the request was sent")

    temporal.start_ingestion = failing_start  # type: ignore[method-assign]
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    service._settings.ingestion_submission_timeout_seconds = 0.0  # type: ignore[attr-defined]

    recovered = await service.recover_pending_submissions()

    assert recovered == 0
    still_pending = await control.tasks.get(task_id)
    assert still_pending is not None
    assert still_pending.status is IngestionTaskState.PENDING
    assert still_pending.summary["submission_state"] == "submitting"

    await _expire_claim(control, task_id)
    temporal.start_ingestion = original_start  # type: ignore[method-assign]

    recovered_after_expiry = await service.recover_pending_submissions()

    assert recovered_after_expiry == 1
    submitted = await control.tasks.get(task_id)
    assert submitted is not None
    assert submitted.status is IngestionTaskState.PENDING
    assert submitted.summary["submission_state"] == "submitted"


@pytest.mark.asyncio
async def test_submit_is_accepted_when_the_workflow_client_cannot_even_connect(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A cold client that fails to connect to Temporal is the same queued-not-failed case.

    Unlike a start call that reaches Temporal and then fails, this failure happens before
    any call is attempted, so nothing is ambiguous: the claim is released immediately and
    the next submit or recovery pass may retry at once.
    """
    service, control, _temporal = service_resources

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    service._client_provider = unreachable  # type: ignore[method-assign]

    accepted = await service.submit(_command(), idempotency_key=None)

    assert accepted["status"] == "PENDING"
    pending = await control.tasks.get(str(accepted["task_id"]))
    assert pending is not None
    assert pending.status is IngestionTaskState.PENDING
    assert pending.summary.get("submission_state") is None


@pytest.mark.asyncio
async def test_recovery_fails_a_submission_stale_past_the_timeout_instead_of_retrying_it(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A row with no claim (the call was never attempted) is fair game for the timeout: there
    is nothing ambiguous to protect, unlike a claimed row whose start may still be in flight.
    """
    service, control, temporal = service_resources

    task_id = await _unsubmitted_task(service, temporal)
    service._settings.ingestion_submission_timeout_seconds = 0.0  # type: ignore[attr-defined]

    recovered = await service.recover_pending_submissions()

    assert recovered == 0
    assert temporal.started == []
    failed = await control.tasks.get(task_id)
    assert failed is not None
    assert failed.status is IngestionTaskState.FAILED
    assert failed.summary["error_code"] == "dependency_unavailable"


@pytest.mark.asyncio
async def test_recovery_still_retries_a_submission_within_the_timeout_window(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources

    async def failing_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raise WorkflowSubmissionError("temporal unreachable")

    temporal.start_ingestion = failing_start  # type: ignore[method-assign]
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])

    recovered = await service.recover_pending_submissions()

    assert recovered == 0
    still_pending = await control.tasks.get(task_id)
    assert still_pending is not None
    assert still_pending.status is IngestionTaskState.PENDING


async def _expire_claim(control: IngestionControlPlaneDatabase, task_id: str) -> None:
    """Backdate a task's submission claim past ``SUBMISSION_CLAIM_STALE_AFTER``, so the next
    claim attempt treats it as abandoned -- without sleeping in real time.
    """
    stale_at = datetime.now(UTC) - SUBMISSION_CLAIM_STALE_AFTER - timedelta(seconds=1)
    await control.tasks.update_summary(
        task_id, {"submission_claimed_at": stale_at.isoformat(timespec="microseconds")}
    )


async def _unsubmitted_task(
    service: IngestionApplicationService, temporal: FakeTemporalClient
) -> str:
    """Register a run whose first start never reached Temporal, leaving it unclaimed and
    PENDING for the outbox.

    The failure is injected before ``start_ingestion`` would be called (the client provider
    itself fails to connect), so the row's submission claim is released immediately -- unlike
    a failure from the start call itself, which is ambiguous and keeps its claim.
    """

    original_provider = service._client_provider

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Could not connect to Temporal gRPC frontend")

    service._client_provider = unreachable  # type: ignore[method-assign]
    accepted = await service.submit(_command(), idempotency_key=None)
    assert accepted["status"] == "PENDING"
    service._client_provider = original_provider  # type: ignore[method-assign]
    return "00000000-0000-4000-8000-000000000001"


@pytest.mark.asyncio
async def test_recovery_claims_the_task_before_starting_it(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """The race: recovery starts the workflow, then a connect failure on the original submit path fails
    the still-PENDING row, and the started run hits FAILED -> RUNNING.
    """
    service, control, temporal = service_resources
    task_id = await _unsubmitted_task(service, temporal)
    original_start = temporal.start_ingestion
    concurrent_outcomes: list[IngestionTaskState | None] = []

    async def start_while_the_submit_path_gives_up(
        source: SourceIngestionInput,
    ) -> RuntimeWorkflowRef:
        concurrent_outcomes.append(
            await control.tasks.fail_if_unsubmitted(
                task_id, summary={"failed_stage": "submission", "error_code": "submission_failed"}
            )
        )
        return await original_start(source)

    temporal.start_ingestion = start_while_the_submit_path_gives_up  # type: ignore[method-assign]

    assert await service.recover_pending_submissions() == 1

    assert concurrent_outcomes == [IngestionTaskState.PENDING]
    task = await control.tasks.get(task_id)
    assert task is not None
    assert task.status == IngestionTaskState.PENDING
    assert task.summary["submission_state"] == "submitted"


@pytest.mark.asyncio
async def test_recovery_releases_the_claim_when_it_cannot_connect(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """No client means nothing was started, so the next pass may retry at once."""
    service, control, _temporal = service_resources
    task_id = await _unsubmitted_task(service, _temporal)
    connect = service._client_provider

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Temporal is unreachable")

    service._client_provider = unreachable  # type: ignore[method-assign]

    assert await service.recover_pending_submissions() == 0

    released = await control.tasks.get(task_id)
    assert released is not None
    assert "submission_state" not in released.summary
    assert "submission_claimed_at" not in released.summary
    assert [task.task_id for task in await control.tasks.pending_submissions()] == [task_id]

    service._client_provider = connect  # type: ignore[method-assign]
    assert await service.recover_pending_submissions() == 1
    submitted = await control.tasks.get(task_id)
    assert submitted is not None
    assert submitted.summary["submission_state"] == "submitted"


@pytest.mark.asyncio
async def test_cancelling_an_unsubmitted_run_succeeds_even_when_the_workflow_client_is_unreachable(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A queued run with no workflow yet has nothing to ask Temporal about, so cancel must not
    depend on Temporal being reachable at all -- not even to connect.
    """
    service, control, temporal = service_resources
    task_id = await _unsubmitted_task(service, temporal)

    async def unreachable() -> FakeTemporalClient:
        raise RuntimeConnectionError("Temporal is unreachable")

    service._client_provider = unreachable  # type: ignore[method-assign]

    result = await service.cancel(task_id, actor="ops@laptop")

    assert result["status"] == "CANCELLED"
    cancelled = await control.tasks.get(task_id)
    assert cancelled is not None
    assert cancelled.status is IngestionTaskState.CANCELLED
    assert cancelled.summary["error_code"] == "workflow_not_found"


@pytest.mark.asyncio
async def test_cancel_asks_temporal_instead_of_forcing_cancelled_on_a_stale_snapshot(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A caller's snapshot can predate a concurrent pass confirming the submission; the run may
    already have a real workflow by then, so cancel must not force CANCELLED on stale data --
    it must reconfirm under the row's own lock and ask Temporal when that fails.
    """
    service, control, temporal = service_resources
    task_id = await _unsubmitted_task(service, temporal)
    stale_snapshot = await control.tasks.get(task_id)
    assert stale_snapshot is not None
    assert stale_snapshot.summary.get("submission_state") is None

    # A concurrent submit/recovery pass confirms the submission after the snapshot was read.
    await control.tasks.update_summary(task_id, {"submission_state": "submitted"})

    store = await service._task_store_provider()
    await service._cancel_workflow(store, stale_snapshot)

    assert task_id in temporal.cancelled
    task = await control.tasks.get(task_id)
    assert task is not None
    assert task.status is not IngestionTaskState.CANCELLED


@pytest.mark.asyncio
async def test_recovery_keeps_the_claim_when_the_start_is_ambiguous(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A failed start call may still have created the workflow: the claim stays until it goes stale, so
    the submit path cannot fail a run that is starting.
    """
    service, control, temporal = service_resources
    task_id = await _unsubmitted_task(service, temporal)

    async def ambiguous_start(source: SourceIngestionInput) -> RuntimeWorkflowRef:
        raise WorkflowSubmissionError("deadline exceeded after the request was sent")

    temporal.start_ingestion = ambiguous_start  # type: ignore[method-assign]

    assert await service.recover_pending_submissions() == 0

    claimed = await control.tasks.get(task_id)
    assert claimed is not None
    assert claimed.status == IngestionTaskState.PENDING
    assert claimed.summary["submission_state"] == "submitting"
    assert await control.tasks.pending_submissions() == ()
    outcome = await control.tasks.fail_if_unsubmitted(
        task_id, summary={"failed_stage": "submission", "error_code": "submission_failed"}
    )
    assert outcome == IngestionTaskState.PENDING


@pytest.mark.asyncio
async def test_recovery_skips_a_task_another_pass_has_claimed(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    task_id = await _unsubmitted_task(service, temporal)
    store = IngestionTaskRegistry(control)

    assert await store.claim_submission(task_id) is not None
    assert await service.recover_pending_submissions() == 0
    assert temporal.started == []


@pytest.mark.asyncio
async def test_progress_is_read_from_the_stored_document_results(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)
    await control.tasks.update_summary(
        task_id,
        {"stage": "PROCESSING_DOCUMENTS", "discovered": 3, "admitted": 3},
    )
    for index in range(3):
        await control.tasks.record_document_result(
            TaskDocumentResult(
                task_id=task_id,
                document_id=f"document:{index}",
                status="published",
                result={
                    "source_item_id": f"adr/{index}.md",
                    "document_kind": "file",
                    "title": f"ADR-{index}",
                },
            )
        )

    task = await service.get_task(task_id)

    assert task["progress"] == {
        "discovered": 3,
        "admitted": 3,
        "processed": 3,
        "succeeded": 3,
        "failed": 0,
        "skipped": 0,
        "removed": 0,
    }
    assert len(temporal.started) == 1


@pytest.mark.asyncio
async def test_cancel_and_retry_apply_postgres_state_rules(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """Who asked is now on the run's own trail, next to its progress events."""
    service, control, temporal = service_resources
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await service.cancel(task_id, actor="ops@laptop")
    assert temporal.cancelled == [task_id]
    control_events = [
        event
        for event in await control.task_events.list_events(task_id)
        if event.name == f"task.{task_id}.control"
    ]
    assert [event.payload for event in control_events] == [
        {"action": "cancel", "actor": "ops@laptop"}
    ]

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
    await control.tasks.record_document_result(
        TaskDocumentResult(
            task_id=task_id,
            document_id="document:permanent",
            status="failed",
            result={
                "safe_error_code": "chunk_invalid",
                "failure_stage": "ChunkAndValidate",
                "retryable": False,
            },
        )
    )
    await control.tasks.finalize(
        task_id,
        IngestionTaskState.FAILED,
        summary={"stage": "COMPLETED", "failed": 2},
    )

    retry = await service.retry_failures(task_id=task_id, document_ids=[])

    assert retry["accepted_document_count"] == 1
    assert temporal.retries[0].tenant_id == "ACME"
    assert temporal.retries[0].document_ids == ("document:retryable",)
    with pytest.raises(IngestionAlreadyCompletedError):
        await service.cancel(task_id)
    with pytest.raises(IngestionAlreadyCompletedError):
        await service.pause(task_id)
    with pytest.raises(IngestionAlreadyCompletedError):
        await service.resume(task_id)


@pytest.mark.asyncio
async def test_retry_of_named_documents_reruns_deterministic_but_not_source_failures(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """A blanket retry skips chunk_invalid; once a fix is deployed the operator can still re-run that
    document by naming it. An unsupported document fails the same way whatever runs it.
    """
    service, control, temporal = service_resources
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)
    for document_id, code, stage in (
        ("document:fixed-bug", "document_release_chunk_invalid", "ChunkAndValidate"),
        ("document:unsupported", "document_release_document_unsupported", "ParseAndNormalize"),
    ):
        await control.tasks.record_document_result(
            TaskDocumentResult(
                task_id=task_id,
                document_id=document_id,
                status="failed",
                result={"safe_error_code": code, "failure_stage": stage, "retryable": False},
            )
        )
    await control.tasks.finalize(
        task_id,
        IngestionTaskState.PARTIAL,
        summary={"stage": "COMPLETED", "failed": 2},
    )

    retry = await service.retry_failures(
        task_id=task_id,
        document_ids=["document:fixed-bug", "document:unsupported"],
    )

    assert retry["accepted_document_count"] == 1
    assert temporal.retries[0].document_ids == ("document:fixed-bug",)


@pytest.mark.asyncio
async def test_pause_and_resume_forward_to_temporal(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    """The Temporal activity settles the durable lifecycle asynchronously. The Temporal activity
    settles the durable lifecycle asynchronously.
    """
    service, control, temporal = service_resources
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)

    paused = await service.pause(task_id)
    assert temporal.paused == [task_id]
    assert paused["status"] == "RUNNING"
    assert paused["message"] == "Pause requested"

    await control.tasks.transition(task_id, IngestionTaskState.PAUSED)
    assert (await control.tasks.get(task_id)).status is IngestionTaskState.PAUSED

    with pytest.raises(IngestionAlreadyPausedError, match="already paused"):
        await service.pause(task_id)
    assert temporal.paused == [task_id]

    with pytest.raises(HarborConflictError, match="finalization from PAUSED"):
        await control.tasks.finalize(
            task_id,
            IngestionTaskState.COMPLETED,
            summary={"stage": "COMPLETED"},
        )

    resumed = await service.resume(task_id)
    assert temporal.resumed == [task_id]
    assert resumed["status"] == "RUNNING"
    assert resumed["message"] == "Resume requested"
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)
    assert (await control.tasks.get(task_id)).status is IngestionTaskState.RUNNING


@pytest.mark.asyncio
async def test_resume_on_an_already_running_task_is_rejected(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)

    with pytest.raises(IngestionActionStateError, match="running") as raised:
        await service.resume(task_id)
    assert raised.value.error_code == "invalid_state"
    assert temporal.resumed == []


@pytest.mark.asyncio
async def test_failed_pause_and_resume_do_not_change_durable_state(
    service_resources: tuple[
        IngestionApplicationService,
        IngestionControlPlaneDatabase,
        FakeTemporalClient,
    ],
) -> None:
    service, control, temporal = service_resources
    accepted = await service.submit(_command(), idempotency_key=None)
    task_id = str(accepted["task_id"])
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)

    async def fail_pause(_task_id: str) -> None:
        raise WorkflowOperationError("pause failed")

    temporal.pause = fail_pause  # type: ignore[method-assign]
    with pytest.raises(HarborConnectionError):
        await service.pause(task_id)
    assert (await control.tasks.get(task_id)).status is IngestionTaskState.RUNNING

    await control.tasks.transition(task_id, IngestionTaskState.PAUSED)

    async def fail_resume(_task_id: str) -> None:
        raise WorkflowOperationError("resume failed")

    temporal.resume = fail_resume  # type: ignore[method-assign]
    with pytest.raises(HarborConnectionError):
        await service.resume(task_id)
    assert (await control.tasks.get(task_id)).status is IngestionTaskState.PAUSED


async def _running_task(
    service: IngestionApplicationService, control: IngestionControlPlaneDatabase
) -> str:
    task_id = str((await service.submit(_command(), idempotency_key=None))["task_id"])
    await control.tasks.transition(task_id, IngestionTaskState.RUNNING)
    return task_id


@pytest.mark.parametrize(
    ("workflow", "recorded"),
    [
        ("terminated", IngestionTaskState.CANCELLED),
        ("canceled", IngestionTaskState.CANCELLED),
        ("failed", IngestionTaskState.FAILED),
        ("timed_out", IngestionTaskState.FAILED),
        ("completed", IngestionTaskState.FAILED),
    ],
)
@pytest.mark.asyncio
async def test_a_run_whose_workflow_ended_unrecorded_is_settled(
    service_resources: tuple[
        IngestionApplicationService, IngestionControlPlaneDatabase, FakeTemporalClient
    ],
    workflow: str,
    recorded: IngestionTaskState,
) -> None:
    service, control, temporal = service_resources
    task_id = await _running_task(service, control)
    task = await control.tasks.get(task_id)
    assert task is not None
    await control.source_scans.start(task.source_scope_id, scan_id=source_scan_id(task_id))
    temporal.statuses[task_id] = workflow

    assert await service.settle_if_ended(task_id) is True

    settled = await control.tasks.get(task_id)
    assert settled is not None and settled.status is recorded
    assert settled.summary["error_code"] == f"workflow_{workflow}"
    assert not await control.source_scans.has_running_scan(task.source_scope_id)


@pytest.mark.parametrize(
    "workflow",
    [
        "running",
        "paused",
        "continued_as_new",
        "unknown",
        WorkflowNotFoundError("Could not describe ingestion task: task not found"),
        WorkflowOperationError("Could not describe ingestion task"),
    ],
    ids=["running", "paused", "continued", "unknown", "not-found", "unreachable"],
)
@pytest.mark.asyncio
async def test_a_run_whose_workflow_may_still_run_stays_active(
    service_resources: tuple[
        IngestionApplicationService, IngestionControlPlaneDatabase, FakeTemporalClient
    ],
    workflow: str | Exception,
) -> None:
    service, control, temporal = service_resources
    task_id = await _running_task(service, control)
    temporal.statuses[task_id] = workflow

    assert await service.settle_if_ended(task_id) is False

    task = await control.tasks.get(task_id)
    assert task is not None and task.status is IngestionTaskState.RUNNING


@pytest.mark.asyncio
async def test_cancelling_a_run_terminated_in_temporal_records_its_end(
    service_resources: tuple[
        IngestionApplicationService, IngestionControlPlaneDatabase, FakeTemporalClient
    ],
) -> None:
    service, control, temporal = service_resources
    task_id = await _running_task(service, control)
    temporal.statuses[task_id] = "terminated"

    result = await service.cancel(task_id, actor="ops@laptop")

    assert result["status"] == "CANCELLED"
    assert temporal.cancelled == []
    task = await control.tasks.get(task_id)
    assert task is not None and task.status is IngestionTaskState.CANCELLED


@pytest.mark.asyncio
async def test_a_workflow_lookup_that_hangs_leaves_the_run_active(
    service_resources: tuple[
        IngestionApplicationService, IngestionControlPlaneDatabase, FakeTemporalClient
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, control, temporal = service_resources
    monkeypatch.setattr(ingestion_service, "_WORKFLOW_LOOKUP_SECONDS", 0.05)
    task_id = await _running_task(service, control)
    temporal.statuses[task_id] = "hang"

    assert await service.settle_if_ended(task_id) is False
