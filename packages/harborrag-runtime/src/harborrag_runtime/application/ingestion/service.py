"""Postgres-authoritative application service for the public ingestion API."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import timedelta
from enum import Enum, auto
from typing import assert_never

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborConnectionError,
    HarborValidationError,
    IngestionActionStateError,
    IngestionAlreadyCompletedError,
    IngestionAlreadyPausedError,
    IngestionIdempotencyConflictError,
    IngestionNotFoundError,
    IngestionRetryConflictError,
)
from harborrag_core.contracts.events import HarborEvent, event_prefix
from harborrag_core.ingestion import (
    SUBMISSION_STATE_KEY,
    IngestionTask,
    IngestionTaskState,
    SubmissionState,
)
from harborrag_core.ingestion.run_contracts import (
    IngestionRetryRequest,
    PreparedSourceSubmission,
    RunKind,
    SourceSubmission,
)
from harborrag_core.ingestion.source_query import SourceQuery
from harborrag_core.invariants import require
from harborrag_core.observability.log_events import (
    FailureKind,
    log_event,
    log_failure,
)
from harborrag_engine.control_plane.connection_views import ingestion_status
from harborrag_engine.ingestion.models import IngestionCreateCommand
from harborrag_engine.ingestion.presenters import (
    STATUS_NAMES,
    TERMINAL_STATES,
    request_hash,
    task_id,
    task_response,
)
from harborrag_engine.ingestion.recovery import retry_from_task, source_from_task
from harborrag_runtime.config.errors import ConnectorConfigurationError
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.errors import (
    RuntimeConnectionError,
    WorkflowNotFoundError,
    WorkflowNotRunningError,
    WorkflowOperationError,
    WorkflowServiceUnavailableError,
    WorkflowSubmissionError,
)

from .ports import (
    ClientProvider,
    ExpectedProcessing,
    PublicTaskStore,
    SourceInputBuilder,
    TaskIdFactory,
    TaskStoreProvider,
)
from .progress_bridge import CONTROL_AUDIT
from .retry_processing import require_current_processing
from .retry_selection import retryable_document_ids

logger = logging.getLogger("harborrag.runtime.application.ingestion.service")

_DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
_WORKFLOW_LOOKUP_SECONDS = 5.0
_PAUSED_WORKFLOW = "paused"
_UNKNOWN_WORKFLOW = "unknown"
_ENDED_WORKFLOW_STATES = {
    "terminated": IngestionTaskState.CANCELLED,
    "canceled": IngestionTaskState.CANCELLED,
    "failed": IngestionTaskState.FAILED,
    "timed_out": IngestionTaskState.FAILED,
    "completed": IngestionTaskState.FAILED,
}
_GONE_WORKFLOW_REASONS: dict[type[WorkflowOperationError], str] = {
    WorkflowNotFoundError: "workflow_not_found",
    WorkflowNotRunningError: "workflow_closed",
}


class _StaleOutcome(Enum):
    """What the submission timeout did with one pending task."""

    NOT_STALE = auto()
    """The task is still within the timeout, so the outbox starts it as usual."""
    FAILED = auto()
    """The task was still unsubmitted and is now failed as ``dependency_unavailable``."""
    RETRY = auto()
    """A claim holds the task and its start may have landed, so the outbox retries it."""
    SKIP = auto()
    """The task moved on or vanished, or failing it raised."""


async def record_control_action(
    store: PublicTaskStore, task_id: str, *, action: str, actor: str | None
) -> None:
    """Append who asked for pause/resume/cancel to the run's own event trail.

    ``cancelled_at_safe_boundary`` used to be the only trace a cancellation
    left, with nothing saying whether an operator, the API or a script asked
    for it. The event sits in the run's event log, where anyone asking "why
    did this stop" already looks; the HTTP event stream does not carry it.
    """
    await store.append_task_event(
        task_id,
        HarborEvent(
            name=f"{event_prefix(task_id)}{CONTROL_AUDIT}",
            trace_id=task_id,
            payload={"action": action, "actor": actor or "unknown"},
        ),
    )


class IngestionApplicationService:
    """Coordinate API persistence and workflow submission, never ingestion work.

    Args:
        settings: Runtime settings; the tenant ID defaults retry requests.
        client_provider: Returns the ingestion gateway that starts and controls workflows.
        task_store_provider: Returns the durable task store.
        source_input_builder: Prepares a submission from the connection it names.
        task_id_factory: Generates task IDs; random UUIDs when omitted.
        expected_processing: Builds the processing profile a stored run would get now. Without
            it, a retry of an outdated run is refused by the worker instead of here.
    """

    def __init__(  # noqa: PLR0913 - the collaborators the service composes
        self,
        settings: RuntimeSettings,
        *,
        client_provider: ClientProvider,
        task_store_provider: TaskStoreProvider,
        source_input_builder: SourceInputBuilder,
        task_id_factory: TaskIdFactory | None = None,
        expected_processing: ExpectedProcessing | None = None,
    ) -> None:
        self._settings = settings
        self._client_provider = client_provider
        self._task_store_provider = task_store_provider
        self._source_input_builder = source_input_builder
        self._task_id_factory = task_id_factory or task_id
        self._expected_processing = expected_processing

    async def submit(
        self,
        command: IngestionCreateCommand,
        *,
        idempotency_key: str | None,
    ) -> dict[str, object]:
        """Register an ingestion and start its workflow, or return the run its key already made.

        A workflow start that fails leaves the run queued, and it is still answered as
        accepted. The outbox (``recover_pending_submissions``) starts it once the workflow
        service is reachable again, or fails it once the submission timeout passes.

        Args:
            command: The validated ingestion request.
            idempotency_key: Caller key; a repeat with the same request returns the first run.

        Returns:
            The accepted task's ID, status, message and submission time.

        Raises:
            IngestionIdempotencyConflictError: The key was used for a different request.
            HarborValidationError: The connection's settings cannot build its connector.
        """
        source = await self._build_source(command)
        hashed_request = request_hash(command.public_request)
        store = await self._task_store_provider()
        try:
            registration = await store.register(
                source,
                idempotency_key=idempotency_key,
                request_hash=hashed_request if idempotency_key is not None else None,
                actor=command.actor,
                actor_type=command.actor_type,
            )
        except HarborConflictError as error:
            raise IngestionIdempotencyConflictError(str(error)) from error
        task = registration.task
        if (
            task.status is IngestionTaskState.PENDING
            and task.summary.get(SUBMISSION_STATE_KEY) != SubmissionState.SUBMITTED
        ):
            submitted_source = source if registration.created else source_from_task(task)
            claim = await store.claim_submission(task.task_id)
            if claim is not None:
                await self._start_claimed_source(store, task, submitted_source, claim)
        else:
            log_event(
                logger,
                "ingestion.existing_run_returned",
                task_id=task.task_id,
                tenant_id=task.request.get("tenant_id"),
                connection_id=task.request.get("connection_id"),
            )
        submitted_at = require(
            task.submitted_at,
            "registered ingestion task is missing submitted_at",
        )
        return {
            "task_id": task.task_id,
            "status": "PENDING",
            "message": (
                "Ingestion task accepted"
                if registration.created
                else "Existing ingestion task returned"
            ),
            "submitted_at": submitted_at,
        }

    async def _start_claimed_source(
        self,
        store: PublicTaskStore,
        task: IngestionTask,
        source: PreparedSourceSubmission,
        claim: str,
    ) -> None:
        """Start a claimed run's workflow; a failed start leaves the run queued for the outbox.

        The claim goes back at once when no workflow can exist, so the outbox retries the
        run on its next pass and the submission timeout can still fail it. A start that may
        have landed keeps its claim until it goes stale.
        """
        start_called = False
        try:
            client = await self._client_provider()
            start_called = True
            workflow = await client.start_ingestion(source)
        except (WorkflowSubmissionError, RuntimeConnectionError) as error:
            log_failure(
                logger,
                "ingestion.workflow_submission_failed",
                error,
                FailureKind.CLASSIFIED,
                task_id=source.task_id,
                tenant_id=source.tenant_id,
                connection_id=source.connection_id,
            )
            if _claim_is_safe_to_release(task, error, start_called=start_called):
                await self._release_claim(store, task.task_id, claim)
            return
        await self._confirm_submitted(store, task.task_id)
        log_event(
            logger,
            "ingestion.submitted",
            task_id=source.task_id,
            workflow_id=workflow.workflow_id,
            tenant_id=source.tenant_id,
            connection_id=source.connection_id,
            mode="force" if source.force_reprocess else "incremental",
        )

    async def get_task(self, task_id: str) -> dict[str, object]:
        """Return the public document of a run.

        Args:
            task_id: The run to read.

        Returns:
            The run's public document with its progress counts.

        Raises:
            IngestionNotFoundError: No such run.
        """
        store = await self._task_store_provider()
        task = await self._required_task(store, task_id)
        counts = await store.progress(task_id)
        return task_response(task, counts)

    async def recover_pending_submissions(self, *, limit: int = 100) -> int:
        """Restart durable tasks left between database commit and execution start.

        Each task is claimed under its row lock before the start, so the submit path
        cannot fail it in between (a started run would then hit FAILED -> RUNNING).
        The claim is released when no workflow can exist: no client, a failure before
        the start call, or a workflow service that stayed unreachable. Any other failed
        start is ambiguous, since the workflow may exist. Its claim, like that of a pass
        that dies mid-start, stays until it is stale; the store then hands the task out
        again, and the retry is idempotent because a start treats an existing workflow id
        as success. A task another pass owns, or that started or settled meanwhile,
        yields no claim and is skipped. Once the workflow service is unreachable, the
        rest of the pass skips starts, since each would wait out the client's retries.

        A task with no claim, still unsubmitted past ``ingestion_submission_timeout_seconds``,
        is failed as ``dependency_unavailable`` instead of retried. A claimed task is exempt,
        because its start may have landed, and keeps retrying until a start settles it.

        Args:
            limit: Most pending tasks to examine in this pass.

        Returns:
            The number of tasks whose workflow was started.
        """
        store = await self._task_store_provider()
        timeout = timedelta(seconds=self._settings.ingestion_submission_timeout_seconds)
        recovered = 0
        service_unreachable = False
        for task in await store.pending_submissions(limit=limit):
            match await self._stale_outcome(store, task, timeout):
                case _StaleOutcome.FAILED | _StaleOutcome.SKIP:
                    continue
                case _StaleOutcome.NOT_STALE | _StaleOutcome.RETRY:
                    pass
                case unexpected:
                    assert_never(unexpected)
            if service_unreachable:
                continue
            claim = await self._claim_for_recovery(store, task)
            if claim is None:
                continue
            error = await self._start_recovered(store, task, claim)
            if error is None:
                recovered += 1
            elif isinstance(error, (WorkflowServiceUnavailableError, RuntimeConnectionError)):
                service_unreachable = True
        return recovered

    @staticmethod
    async def _claim_for_recovery(store: PublicTaskStore, task: IngestionTask) -> str | None:
        """Claim a pending task for an outbox start; ``None`` when owned, settled or failing."""
        try:
            return await store.claim_submission(task.task_id)
        except Exception as error:  # noqa: BLE001 - one bad task must not starve the outbox
            log_failure(
                logger,
                "ingestion.pending_submission_claim_failed",
                error,
                FailureKind.UNEXPECTED,
                task_id=task.task_id,
            )
            return None

    async def _start_recovered(
        self, store: PublicTaskStore, task: IngestionTask, claim: str
    ) -> Exception | None:
        """Start a claimed pending task's workflow and confirm it.

        Returns:
            The error that stopped the start, or ``None`` once the workflow started.
        """
        start_called = False
        try:
            client = await self._client_provider()
            if RunKind.of(task.request) is RunKind.RETRY:
                retry = retry_from_task(task)
                start_called = True
                await client.start_retry_failures(retry)
            else:
                source = source_from_task(task)
                start_called = True
                await client.start_ingestion(source)
        except Exception as error:  # noqa: BLE001 - one bad task must not starve the outbox
            log_failure(
                logger,
                "ingestion.pending_submission_recovery_failed",
                error,
                FailureKind.UNEXPECTED,
                task_id=task.task_id,
            )
            if _claim_is_safe_to_release(task, error, start_called=start_called):
                await self._release_claim(store, task.task_id, claim)
            return error
        await self._confirm_submitted(store, task.task_id)
        return None

    @staticmethod
    async def _confirm_submitted(store: PublicTaskStore, task_id: str) -> None:
        """Mark a started run ``submitted``; a failed write leaves a claim the outbox re-confirms."""
        try:
            await store.update_summary(
                task_id, {SUBMISSION_STATE_KEY: SubmissionState.SUBMITTED.value}
            )
        except Exception as error:  # noqa: BLE001 - the run started; a stale claim is re-tried
            log_failure(
                logger,
                "ingestion.recovered_submission_unconfirmed",
                error,
                FailureKind.UNEXPECTED,
                task_id=task_id,
            )

    @classmethod
    async def _stale_outcome(
        cls, store: PublicTaskStore, task: IngestionTask, timeout: timedelta
    ) -> _StaleOutcome:
        """Fail ``task`` as ``dependency_unavailable`` if it sat unsubmitted past ``timeout``."""
        if task.submitted_at is None or utc_now() - task.submitted_at <= timeout:
            return _StaleOutcome.NOT_STALE
        return await cls._fail_stale_submission(store, task)

    @staticmethod
    async def _fail_stale_submission(store: PublicTaskStore, task: IngestionTask) -> _StaleOutcome:
        """Fail a task whose submission has sat unconfirmed past the timeout, if still eligible."""
        try:
            state = await store.fail_if_unsubmitted(
                task.task_id,
                summary={**task.summary, "error_code": _DEPENDENCY_UNAVAILABLE},
            )
        except Exception as error:  # noqa: BLE001 - one bad task must not starve the outbox
            log_failure(
                logger,
                "ingestion.submission_timeout_failed",
                error,
                FailureKind.UNEXPECTED,
                task_id=task.task_id,
            )
            return _StaleOutcome.SKIP
        if state is IngestionTaskState.FAILED:
            log_event(
                logger,
                "ingestion.submission_timed_out",
                level=logging.WARNING,
                task_id=task.task_id,
            )
            return _StaleOutcome.FAILED
        if state is IngestionTaskState.PENDING:
            return _StaleOutcome.RETRY
        return _StaleOutcome.SKIP

    @staticmethod
    async def _release_claim(store: PublicTaskStore, task_id: str, claim: str) -> None:
        """Give a submission claim back so the next recovery pass can take the task."""
        try:
            await store.release_submission_claim(task_id, claim)
        except Exception as error:  # noqa: BLE001 - the claim goes stale and is retried anyway
            log_failure(
                logger,
                "ingestion.submission_claim_release_failed",
                error,
                FailureKind.UNEXPECTED,
                task_id=task_id,
            )

    async def pause(self, task_id: str, *, actor: str | None = None) -> dict[str, object]:
        """Pause a run's workflow and record who asked.

        A run paused in Temporal is refused before it is signalled: its workflow would
        apply the signal once unpaused there, and pause again.

        Args:
            task_id: The run to pause.
            actor: Principal recorded as asking; ``unknown`` when None.

        Returns:
            The run's ID, its status and a message.

        Raises:
            IngestionNotFoundError: No such run.
            IngestionActionStateError: The run is a retry run, which can only be cancelled.
            IngestionAlreadyCompletedError: The run already ended.
            IngestionAlreadyPausedError: The run is already paused, here or in Temporal.
            HarborConnectionError: The workflow service could not take the request.
        """
        store = await self._task_store_provider()
        task = await self._required_task(store, task_id)
        _refuse_retry_run(task, "paused")
        if task.status in TERMINAL_STATES:
            raise IngestionAlreadyCompletedError("The ingestion task is already complete.")
        if (
            task.status is IngestionTaskState.PAUSED
            or await self._execution_status(task) == _PAUSED_WORKFLOW
        ):
            raise IngestionAlreadyPausedError("The ingestion task is already paused.")
        try:
            await (await self._client_provider()).pause(task_id)
        except WorkflowOperationError as error:
            raise HarborConnectionError("Ingestion pause is temporarily unavailable.") from error
        await record_control_action(store, task_id, action="pause", actor=actor)
        return {
            "task_id": task.task_id,
            "status": STATUS_NAMES[task.status],
            "message": "Pause requested",
        }

    async def resume(self, task_id: str, *, actor: str | None = None) -> dict[str, object]:
        """Resume a paused run's workflow and record who asked.

        A queued or running run is resumed too when its workflow is paused in Temporal
        or holds a pause it has not applied yet, such as one sent during discovery.

        Args:
            task_id: The run to resume.
            actor: Principal recorded as asking; ``unknown`` when None.

        Returns:
            The run's ID, its status and a message.

        Raises:
            IngestionNotFoundError: No such run.
            IngestionActionStateError: The run is a retry run, which can only be cancelled,
                or it is queued or running with no pause pending.
            IngestionAlreadyCompletedError: The run already ended.
            HarborConnectionError: The workflow service could not take the request.
        """
        store = await self._task_store_provider()
        task = await self._required_task(store, task_id)
        _refuse_retry_run(task, "resumed")
        if task.status in TERMINAL_STATES:
            raise IngestionAlreadyCompletedError("The ingestion task is already complete.")
        if task.status is not IngestionTaskState.PAUSED and not await self._pause_pending(task_id):
            raise IngestionActionStateError(
                f"cannot resume an ingestion that is {ingestion_status(task.status)}"
            )
        try:
            await (await self._client_provider()).resume(task_id)
        except WorkflowOperationError as error:
            raise HarborConnectionError("Ingestion resume is temporarily unavailable.") from error
        await record_control_action(store, task_id, action="resume", actor=actor)
        return {
            "task_id": task.task_id,
            "status": STATUS_NAMES[IngestionTaskState.RUNNING],
            "message": "Resume requested",
        }

    async def _pause_pending(self, task_id: str) -> bool:
        """Whether the run's workflow is paused in Temporal or holds an unapplied pause.

        The workflow takes a pause at its next batch boundary, so one sent during
        discovery leaves the run RUNNING for hours. An unknown answer counts as none.
        """
        try:
            status = await (await self._client_provider()).get_status(task_id)
        except Exception as error:  # noqa: BLE001 - an unknown answer keeps the already-running refusal
            log_failure(
                logger,
                "ingestion.pause_status_unavailable",
                error,
                FailureKind.EXPECTED,
                task_id=task_id,
            )
            return False
        return status.paused and not status.cancel_requested

    async def cancel(self, task_id: str, *, actor: str | None = None) -> dict[str, object]:
        """Cancel an unfinished run and record who asked.

        A run whose workflow already ended outside HarborRAG is settled instead of cancelled.

        Args:
            task_id: The run to cancel.
            actor: Principal recorded as asking; ``unknown`` when None.

        Returns:
            The run's ID, its status and a message.

        Raises:
            IngestionNotFoundError: No such run.
            IngestionAlreadyCompletedError: The run already ended.
            HarborConnectionError: The workflow service could not take the request.
        """
        store = await self._task_store_provider()
        task = await self._required_task(store, task_id)
        if task.status in TERMINAL_STATES:
            raise IngestionAlreadyCompletedError("The ingestion task is already complete.")
        if await self.settle_if_ended(task_id):
            task = await self._required_task(store, task_id)
        else:
            task = await self._cancel_workflow(store, task)
        await record_control_action(store, task_id, action="cancel", actor=actor)
        return {
            "task_id": task.task_id,
            "status": STATUS_NAMES[task.status],
            "message": "Cancellation requested",
        }

    async def _cancel_workflow(self, store: PublicTaskStore, task: IngestionTask) -> IngestionTask:
        """Ask the run's workflow to cancel and return the run as it now stands.

        A queued source run whose workflow start is unconfirmed is cancelled locally,
        without the workflow service, so it can be cancelled while Temporal is down. A
        start confirmed since the caller's snapshot falls through to ask Temporal, since
        a workflow now exists. A run whose workflow is gone or closed some other way, such
        as one whose history passed the namespace retention, is recorded as cancelled here
        too, since no workflow is left to record it.

        Args:
            store: The run registry.
            task: The run to cancel.

        Returns:
            The run, re-read when it was recorded as cancelled here.

        Raises:
            HarborConnectionError: Temporal could not take the request.
        """
        kind = RunKind.of(task.request)
        if _may_await_submission(task, kind) and await self._cancel_unsubmitted(
            store, task.task_id, reason="workflow_not_found"
        ):
            return await self._required_task(store, task.task_id)
        try:
            await (await self._client_provider()).cancel(task.task_id, kind)
        except WorkflowOperationError as error:
            reason = _GONE_WORKFLOW_REASONS.get(type(error))
            if reason is None:
                raise HarborConnectionError(
                    "Ingestion cancellation is temporarily unavailable."
                ) from error
            await store.close_abandoned(task.task_id, IngestionTaskState.CANCELLED, reason=reason)
            return await self._required_task(store, task.task_id)
        except RuntimeConnectionError as error:
            raise HarborConnectionError(
                "Ingestion cancellation is temporarily unavailable."
            ) from error
        return task

    async def _cancel_unsubmitted(
        self, store: PublicTaskStore, task_id: str, *, reason: str
    ) -> bool:
        """Record a queued run as cancelled while its workflow start is still unconfirmed.

        The store re-checks that under the row's lock, not the caller's snapshot. A free
        submission claim is held meanwhile so recovery cannot start the run. A claim another
        pass holds does not stop the cancel: a start that goes through gets no further than
        the run's first activity, which refuses a cancelled run.

        Returns:
            Whether the run was recorded as cancelled here.
        """
        claim = await store.claim_submission(task_id)
        try:
            state = await store.cancel_if_unsubmitted(task_id, reason=reason)
        finally:
            if claim is not None:
                await self._release_claim(store, task_id, claim)
        return state is IngestionTaskState.CANCELLED

    async def settle_if_ended(self, task_id: str) -> bool:
        """Record the end of a run whose workflow ended without recording it.

        A workflow terminated in Temporal never runs the step that records its end,
        so its run would stay active and block its connection. The run's own workflow
        is described: ``harborrag-retry:<id>`` for a retry run, ``harborrag-source:<id>``
        otherwise. Only a workflow Temporal reports as ended settles a run; any other
        answer, paused or not found included, leaves it active, since a queued run may
        not be submitted yet.

        Args:
            task_id: The run to check.

        Returns:
            True when the run is over and its record says so, or its record is gone;
            False while it may run.
        """
        store = await self._task_store_provider()
        task = await store.get(task_id)
        if task is None or task.status in TERMINAL_STATES:
            return True
        try:
            return (await self.reconcile_task(task)).status in TERMINAL_STATES
        except IngestionNotFoundError:
            return True

    async def reconcile_task(self, task: IngestionTask) -> IngestionTask:
        """Read the effective run state, settling ended workflows in the registry.

        A native Temporal pause prevents workflow tasks, not activities already running.
        Reflect it in the read without changing the durable ingestion lifecycle: an
        in-flight activity must still be able to finalize the run. Unpausing then exposes
        the stored lifecycle again, including any cooperative ingestion pause.

        Args:
            task: The run as the caller read it.

        Returns:
            The run as it now stands; the stored run when Temporal cannot be read.

        Raises:
            IngestionNotFoundError: The run was deleted meanwhile.
        """
        if task.status in TERMINAL_STATES:
            return task
        task_id = task.task_id
        store = await self._task_store_provider()
        status = await self._execution_status(task)
        state = _ENDED_WORKFLOW_STATES.get(status)
        if state is None:
            current = await self._required_task(store, task_id)
            if status == _PAUSED_WORKFLOW and current.status not in TERMINAL_STATES:
                return current.model_copy(update={"status": IngestionTaskState.PAUSED})
            return current
        await store.close_abandoned(task_id, state, reason=f"workflow_{status}")
        log_event(
            logger,
            "ingestion.run_ended_outside_harborrag",
            level=logging.WARNING,
            task_id=task_id,
            workflow_status=status,
            task_status=state.value,
        )
        return await self._required_task(store, task_id)

    async def _execution_status(self, task: IngestionTask) -> str:
        """Return the status of the run's workflow in Temporal, ``unknown`` when it cannot be read."""
        try:
            async with asyncio.timeout(_WORKFLOW_LOOKUP_SECONDS):
                return await (await self._client_provider()).execution_status(
                    task.task_id, RunKind.of(task.request)
                )
        except Exception as error:  # noqa: BLE001 - an unknown answer keeps the run active
            log_event(
                logger,
                "ingestion.workflow_status_unavailable",
                level=logging.DEBUG,
                task_id=task.task_id,
                error=error,
            )
            return _UNKNOWN_WORKFLOW

    async def retry_failures(
        self,
        *,
        task_id: str,
        document_ids: Sequence[str],
        actor: str | None = None,
        actor_type: str | None = None,
    ) -> dict[str, object]:
        """Start a retry run of a finished run's failed documents.

        The retry run is claimed before its start, as in ``submit``, so the submission
        timeout cannot fail a start in flight. A start that fails leaves the run queued and
        still accepted: the outbox starts it later, or the timeout fails it. A claim another
        pass already holds means that pass starts the run, so this call starts nothing.

        Args:
            task_id: The finished run.
            document_ids: Documents to retry; empty retries every retryable failure.
            actor: Principal recorded on the retry run.
            actor_type: ``user`` or ``api_key``.

        Returns:
            The original and retry task IDs and the number of documents accepted.

        Raises:
            IngestionNotFoundError: No such run.
            IngestionRetryConflictError: The run is not finished, has no retryable failures or
                was processed with a profile this deployment no longer builds.
            HarborConnectionError: The submission timeout failed the retry run before this
                call could claim it.
        """
        store = await self._task_store_provider()
        original = await self._required_task(store, task_id)
        if original.status not in TERMINAL_STATES:
            raise IngestionRetryConflictError(
                "Failed documents can be retried after the ingestion task is complete."
            )
        selected = await retryable_document_ids(
            store,
            task_id=task_id,
            requested=document_ids,
        )
        if not selected:
            raise IngestionRetryConflictError(
                "The ingestion task has no matching retryable document failures."
            )
        if self._expected_processing is not None:
            await require_current_processing(
                store, original, self._expected_processing, settings=self._settings
            )
        retry_task_id = self._task_id_factory()
        registration = await store.register_retry(
            retry_task_id=retry_task_id,
            original=original,
            document_ids=selected,
            actor=actor,
            actor_type=actor_type,
        )
        tenant_id = str(original.request.get("tenant_id") or self._settings.tenant_id)
        retry = IngestionRetryRequest(
            retry_task_id=retry_task_id,
            original_task_id=task_id,
            tenant_id=tenant_id,
            document_ids=tuple(selected),
        )
        accepted: dict[str, object] = {
            "task_id": task_id,
            "retry_task_id": registration.task.task_id,
            "accepted_document_count": len(selected),
            "message": "Failed documents accepted for retry",
        }
        claim = await store.claim_submission(registration.task.task_id)
        if claim is not None:
            await self._start_claimed_retry(store, registration.task, retry, claim)
            return accepted
        current = await self._required_task(store, registration.task.task_id)
        if current.status is IngestionTaskState.FAILED:
            raise HarborConnectionError("Ingestion retry service is temporarily unavailable.")
        return accepted

    async def _start_claimed_retry(
        self,
        store: PublicTaskStore,
        task: IngestionTask,
        retry: IngestionRetryRequest,
        claim: str,
    ) -> None:
        """Start a claimed retry run's workflow; a failed start leaves it queued for the outbox.

        The claim goes back at once when no workflow can exist, and stays until it goes stale
        when the start may have landed.
        """
        start_called = False
        try:
            client = await self._client_provider()
            start_called = True
            await client.start_retry_failures(retry)
        except (WorkflowSubmissionError, RuntimeConnectionError) as error:
            log_failure(
                logger,
                "ingestion.retry_submission_failed",
                error,
                FailureKind.CLASSIFIED,
                task_id=task.task_id,
            )
            if _claim_is_safe_to_release(task, error, start_called=start_called):
                await self._release_claim(store, task.task_id, claim)
            return
        await self._confirm_submitted(store, task.task_id)

    async def _build_source(self, command: IngestionCreateCommand) -> PreparedSourceSubmission:
        """Prepare the submission of the connection ``command`` names.

        Args:
            command: The validated ingestion request.

        Returns:
            The provider-neutral input of the new run.

        Raises:
            HarborValidationError: The connection's settings cannot build its connector.
        """
        try:
            source = await self._source_input_builder(
                self._settings,
                SourceSubmission(
                    task_id=self._task_id_factory(),
                    tenant_id=command.tenant_id,
                    connector_name=command.connection_id,
                    connection_id=command.connection_id,
                    source_scope_id=command.source_scope_id,
                    force_reprocess=command.force_reprocess,
                    query=SourceQuery(updated_after=command.updated_after),
                ),
            )
        except ConnectorConfigurationError as error:
            raise HarborValidationError(str(error)) from error
        return source

    @staticmethod
    async def _required_task(
        store: PublicTaskStore,
        task_id: str,
    ) -> IngestionTask:
        """Return the run, or raise ``IngestionNotFoundError`` when there is none."""
        task = await store.get(task_id)
        if task is None:
            raise IngestionNotFoundError("Ingestion task was not found.")
        return task


def _refuse_retry_run(task: IngestionTask, past: str) -> None:
    """Raise for a retry run: its workflow can be cancelled but not paused or resumed.

    Args:
        task: The run an action was asked for.
        past: The refused action in the past tense, such as ``paused``.

    Raises:
        IngestionActionStateError: ``task`` is a retry run.
    """
    if RunKind.of(task.request) is RunKind.RETRY:
        raise IngestionActionStateError(f"retry runs cannot be {past}; cancel the run instead")


def _may_await_submission(task: IngestionTask, kind: RunKind) -> bool:
    """Whether ``task`` is a queued source run whose workflow start was never confirmed."""
    return (
        kind is RunKind.SOURCE
        and task.status is IngestionTaskState.PENDING
        and task.summary.get(SUBMISSION_STATE_KEY) != SubmissionState.SUBMITTED
    )


def _claim_is_safe_to_release(task: IngestionTask, error: Exception, *, start_called: bool) -> bool:
    """Whether a failed start leaves no workflow that might exist, so its claim can go back.

    ``task`` is the run as read before this pass claimed it. A start that called Temporal
    is ambiguous unless Temporal stayed unreachable throughout, and an earlier pass's
    ambiguous start stays ambiguous even when this pass never calls Temporal.
    """
    if task.summary.get(SUBMISSION_STATE_KEY) == SubmissionState.SUBMITTING:
        return False
    return not start_called or isinstance(error, WorkflowServiceUnavailableError)
