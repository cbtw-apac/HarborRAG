"""Ingestion task registry backed by the control plane."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_core.contracts.errors import HarborConflictError
from harborrag_core.contracts.events import HarborEvent
from harborrag_core.ingestion import (
    DEFAULT_ACTOR_TYPE,
    TASK_PROVENANCE_KEYS,
    ActiveDocumentVersion,
    FailurePage,
    IngestionTask,
    IngestionTaskState,
    StoredFailure,
    TaskDocumentPage,
    TaskDocumentResult,
    TaskPage,
    TaskRegistration,
    TaskTrigger,
)
from harborrag_core.ingestion.run_contracts import (
    PreparedSourceSubmission,
    require_supported_parser_settings,
)
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.security import AccessContext
from harborrag_engine.ingestion.source.tasks import pending_source_task, source_scan_id
from harborrag_runtime.composition.resources import build_ingestion_control
from harborrag_runtime.config.settings import RuntimeSettings

from .source_conversion import to_source_request

_PINNED_SETTINGS_KEYS = ("settings_revision", "run_settings")


class IngestionTaskRegistry:
    """Persist the PENDING task before its execution provider is called."""

    def __init__(self, control: IngestionControlPlaneDatabase) -> None:
        """Use the supplied control plane for task registration and lookup."""
        self._control = control

    @classmethod
    async def connect(
        cls,
        settings: RuntimeSettings,
    ) -> IngestionTaskRegistry:
        """Connect to the control plane and return a registry."""
        control = build_ingestion_control(settings)
        await control.connect()
        if settings.env == "dev":
            await control.provision()
        return cls(control)

    async def register(
        self,
        source: PreparedSourceSubmission,
        *,
        idempotency_key: str | None = None,
        request_hash: str | None = None,
        actor: str | None = None,
        actor_type: str | None = None,
    ) -> TaskRegistration:
        """Register a task for a prepared submission, idempotent by key."""
        request = to_source_request(source)
        await self._control.source_scans.register_scope(
            tenant_id=request.tenant_id,
            source_scope_id=request.source_scope_id,
            connector_type=request.connector_type.value,
            connection_id=request.connection_id,
            configuration_fingerprint=request.configuration_fingerprint,
        )
        task = pending_source_task(request)
        task = task.model_copy(
            update={"request": _with_actor(task.request, actor=actor, actor_type=actor_type)}
        )
        return await self._control.tasks.register(
            task,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )

    async def register_retry(
        self,
        *,
        retry_task_id: str,
        original: IngestionTask,
        document_ids: Sequence[str],
        actor: str | None = None,
        actor_type: str | None = None,
    ) -> TaskRegistration:
        """Register a retry task for documents of an earlier task.

        Raises:
            RetiredParserSettingsError: The original parser settings cannot be replayed.
            HarborInvariantError: The original task lacks a tenant identity.
        """
        request = original.request
        require_supported_parser_settings(request.get("run_settings"))
        tenant_id = request.get("tenant_id")
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise HarborInvariantError("stored ingestion task is missing tenant identity")
        retry_request = {
            "retry_of": original.task_id,
            "tenant_id": tenant_id,
            "document_ids": list(document_ids),
            "connector_name": request["connector_name"],
            "connector_type": request["connector_type"],
            "connection_id": request["connection_id"],
            "source_scope_id": request["source_scope_id"],
            **{key: request[key] for key in _PINNED_SETTINGS_KEYS if key in request},
        }
        return await self._control.tasks.register(
            IngestionTask(
                task_id=retry_task_id,
                source_scope_id=original.source_scope_id,
                status=IngestionTaskState.PENDING,
                request=_with_actor(retry_request, actor=actor, actor_type=actor_type),
            )
        )

    async def latest_for_connection(
        self, *, tenant_id: str, connection_id: str
    ) -> IngestionTask | None:
        """The connection's most recently submitted run, or None."""
        return await self._control.connection_records.latest_task(
            tenant_id=tenant_id, connection_id=connection_id
        )

    async def active_for_connection(
        self, *, tenant_id: str, connection_id: str
    ) -> IngestionTask | None:
        """The connection's pending, running or paused run, or None."""
        return await self._control.connection_records.active_task(
            tenant_id=tenant_id, connection_id=connection_id
        )

    async def connection_document_count(self, *, tenant_id: str, connection_id: str) -> int:
        """How many of the connection's documents are published."""
        return await self._control.connection_records.document_count(
            tenant_id=tenant_id, connection_id=connection_id
        )

    async def source_scope_ids_by_connection(
        self, *, tenant_id: str, connection_ids: Sequence[str]
    ) -> dict[str, list[str]]:
        """The source scopes each connection has been ingested under, in one read."""
        return await self._control.connection_records.source_scope_ids_by_connection(
            tenant_id=tenant_id, connection_ids=connection_ids
        )

    async def source_keys(self, *, tenant_id: str) -> frozenset[str]:
        """Every connection the tenant's runs were registered under, deleted ones included."""
        return await self._control.connection_records.source_keys(tenant_id=tenant_id)

    async def allowed_source_scope_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """The source scopes ``access`` may read, from the permission snapshots.

        Raises:
            HarborConflictError: The reader may read more than ``limit`` source scopes.
        """
        return await self._control.topology.allowed_source_scope_ids(
            tenant_id, access=access, limit=limit
        )

    async def published_connection_ids(
        self, *, tenant_id: str, connection_ids: Sequence[str]
    ) -> set[str]:
        """The connections with at least one published document, in one read."""
        return await self._control.connection_records.published_connection_ids(
            tenant_id=tenant_id, connection_ids=connection_ids
        )

    async def get(self, task_id: str) -> IngestionTask | None:
        """Return the task, or None."""
        return await self._control.tasks.get(task_id)

    async def pending_submissions(self, *, limit: int = 100) -> tuple[IngestionTask, ...]:
        """Return tasks waiting to be submitted."""
        return await self._control.tasks.pending_submissions(limit=limit)

    async def claim_submission(self, task_id: str) -> str | None:
        """Claim a task for submission; return the claim token, or None."""
        return await self._control.tasks.claim_submission(task_id)

    async def release_submission_claim(self, task_id: str, token: str) -> bool:
        """Release a submission claim; return whether the token matched."""
        return await self._control.tasks.release_submission_claim(task_id, token)

    async def list_tasks(  # noqa: PLR0913 - the listing's filters plus keyset position
        self,
        *,
        tenant_ids: frozenset[str] | None = None,
        statuses: Sequence[str] | None = None,
        before_submitted_at: datetime | None = None,
        before_task_id: str | None = None,
        scope_connection_ids: frozenset[str] | None = None,
        created_after: datetime | None = None,
        trigger: TaskTrigger | None = None,
        limit: int = 50,
    ) -> TaskPage:
        """List tasks by filter, newest first."""
        return await self._control.tasks.list_tasks(
            tenant_ids=tenant_ids,
            statuses=statuses,
            before_submitted_at=before_submitted_at,
            before_task_id=before_task_id,
            scope_connection_ids=scope_connection_ids,
            created_after=created_after,
            trigger=trigger,
            limit=limit,
        )

    async def list_active(
        self,
        *,
        after_submitted_at: datetime | None = None,
        after_task_id: str | None = None,
        limit: int = 500,
    ) -> tuple[IngestionTask, ...]:
        """List active tasks in submission order."""
        return await self._control.tasks.list_active(
            after_submitted_at=after_submitted_at, after_task_id=after_task_id, limit=limit
        )

    async def append_task_event(self, task_id: str, event: HarborEvent) -> HarborEvent:
        """Append an event to the task and return it with its sequence."""
        seq = await self._control.task_events.append_event(task_id, event)
        return replace(event, seq=seq)

    async def append_task_event_once(self, task_id: str, event: HarborEvent) -> HarborEvent | None:
        """Append ``event`` unless the run already stored one of that name; ``None`` if it had."""
        seq = await self._control.task_events.append_event_once(task_id, event)
        return None if seq is None else replace(event, seq=seq)

    async def list_task_events(
        self,
        task_id: str,
        *,
        after_seq: int | None = None,
        limit: int = 500,
    ) -> list[HarborEvent]:
        """List the task's events after a sequence."""
        return await self._control.task_events.list_events(
            task_id, after_seq=after_seq, limit=limit
        )

    async def update_summary(
        self,
        task_id: str,
        values: Mapping[str, object],
    ) -> None:
        """Merge values into the task summary."""
        await self._control.tasks.update_summary(task_id, values)

    async def fail_if_unsubmitted(
        self,
        task_id: str,
        *,
        summary: Mapping[str, object],
    ) -> IngestionTaskState | None:
        """Fail the task when it was never submitted; return its new state."""
        return await self._control.tasks.fail_if_unsubmitted(task_id, summary=summary)

    async def cancel_if_unsubmitted(
        self, task_id: str, *, reason: str
    ) -> IngestionTaskState | None:
        """Cancel the task when its start is unconfirmed, then close any scan it opened."""
        state = await self._control.tasks.cancel_if_unsubmitted(task_id, reason=reason)
        if state is IngestionTaskState.CANCELLED:
            await self._control.source_scans.cancel_if_started(source_scan_id(task_id))
        return state

    async def close_abandoned(
        self, task_id: str, state: IngestionTaskState, *, reason: str
    ) -> None:
        """End a run whose workflow closed without recording it, such as one terminated in Temporal.

        Closes the run's source scan if discovery was still open, then moves the run
        to ``state``, keeping its summary and adding ``reason`` as its ``error_code``.
        A run that already ended is left as it is.

        Args:
            task_id: The run to end.
            state: ``CANCELLED`` or ``FAILED``.
            reason: Why the run ended, such as ``workflow_terminated``.
        """
        scan_id = source_scan_id(task_id)
        if state is IngestionTaskState.CANCELLED:
            await self._control.source_scans.cancel_if_started(scan_id)
        else:
            await self._control.source_scans.fail_if_started(scan_id, safe_reason=reason)
        task = await self._control.tasks.get(task_id)
        if task is None:
            return
        try:
            await self._control.tasks.transition(
                task_id, state, summary={**task.summary, "error_code": reason}
            )
        except HarborConflictError:
            return

    async def progress(self, task_id: str) -> dict[str, int]:
        """Return document counts per status for a task."""
        return await self._control.tasks.progress(task_id)

    async def progress_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """Return document counts per status for each task."""
        return await self._control.tasks.progress_for_tasks(task_ids)

    async def failure_stages_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """Return failed-document counts by internal failure step for each task."""
        return await self._control.tasks.failure_stages_for_tasks(task_ids)

    async def document_results_page(
        self,
        task_id: str,
        *,
        statuses: Sequence[str] | None = None,
        after_updated_at: datetime | None = None,
        after_document_id: str | None = None,
        limit: int = 50,
    ) -> TaskDocumentPage:
        """Return one page of per-document results."""
        return await self._control.tasks.document_results_page(
            task_id,
            statuses=statuses,
            after_updated_at=after_updated_at,
            after_document_id=after_document_id,
            limit=limit,
        )

    async def failure_page(  # noqa: PLR0913 - mirrors the repository
        self,
        *,
        tenant_id: str,
        source_keys: frozenset[str] | None,
        error_category: str | None,
        internal_stages: frozenset[str] | None,
        resolved: bool,
        q: str | None,
        before: tuple[datetime, str, str] | None,
        limit: int,
        include_total: bool,
        known_stages: frozenset[str] | None = None,
    ) -> FailurePage:
        """Return one page of failures."""
        return await self._control.failures.page(
            tenant_id=tenant_id,
            source_keys=source_keys,
            error_category=error_category,
            internal_stages=internal_stages,
            resolved=resolved,
            q=q,
            before=before,
            limit=limit,
            include_total=include_total,
            known_stages=known_stages,
        )

    async def failures_for_retry(  # noqa: PLR0913 - query filters are keyword-only
        self,
        *,
        tenant_id: str,
        keys: Sequence[tuple[str, str]] | None,
        source_keys: frozenset[str] | None,
        error_category: str | None,
        internal_stages: frozenset[str] | None,
        limit: int = 1000,
        known_stages: frozenset[str] | None = None,
    ) -> tuple[StoredFailure, ...]:
        """Return failures selected for retry."""
        return await self._control.failures.select(
            tenant_id=tenant_id,
            keys=keys,
            source_keys=source_keys,
            error_category=error_category,
            internal_stages=internal_stages,
            limit=limit,
            known_stages=known_stages,
        )

    async def document_results(self, task_id: str) -> tuple[TaskDocumentResult, ...]:
        """Return every per-document result of the task."""
        return await self._control.tasks.document_results(task_id)

    async def active_versions(
        self,
        document_ids: Sequence[str],
    ) -> dict[str, ActiveDocumentVersion]:
        """Return the active version of each document."""
        return await self._control.document_versions.active_versions(document_ids)

    async def close(self) -> None:
        """Close the control plane connection."""
        await self._control.close()


def _with_actor(
    request: dict[str, Any], *, actor: str | None, actor_type: str | None
) -> dict[str, Any]:
    """Return ``request`` with who started the run; unchanged when nobody is named."""
    if actor is None:
        return request
    actor_key, actor_type_key = TASK_PROVENANCE_KEYS
    return {**request, actor_key: actor, actor_type_key: actor_type or DEFAULT_ACTOR_TYPE}
