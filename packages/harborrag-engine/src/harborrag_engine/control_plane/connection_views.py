"""Presenters that give connections, projects and runs the HTTP API's shapes.

Secrets leave only as their ``SecretStatus``, never as values. Run counters keep
``processed + skipped + failed`` within ``discovered``, because progress events
report that sum as done against ``discovered``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from harborrag_core.domain.connection import Connection
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import IngestionTask, IngestionTaskState
from harborrag_core.ingestion.failure_details import public_failure_detail
from harborrag_core.ingestion.run_contracts import RunKind
from harborrag_core.ingestion.stages import stage_progress
from harborrag_core.security.secret_refs import credentials_view
from harborrag_engine.ingestion.presenters import discovery_skipped_count

ANY_VERSION = -2

_INGESTION_STATUS = {
    IngestionTaskState.PENDING: "queued",
    IngestionTaskState.RUNNING: "running",
    IngestionTaskState.PAUSED: "paused",
    IngestionTaskState.COMPLETED: "succeeded",
    IngestionTaskState.PARTIAL: "succeeded",
    IngestionTaskState.FAILED: "failed",
    IngestionTaskState.CANCELLED: "cancelled",
}

INGESTION_STATES = {
    status: tuple(state.value for state, name in _INGESTION_STATUS.items() if name == status)
    for status in dict.fromkeys(_INGESTION_STATUS.values())
}


def resolve_any_version(expected: int | None, current: int | None) -> int | None:
    """Turn ``If-Match: *`` into the current version, so any stored version matches."""
    if expected == ANY_VERSION and current is not None:
        return current
    return expected


def connection_view(
    connection: Connection,
    *,
    last_ingestion: IngestionTask | None = None,
    progress: Mapping[str, int] | None = None,
    documents: int | None = None,
    next_run_at: datetime | None = None,
) -> dict[str, Any]:
    """Return the spec's ``Connection`` object, with secrets reduced to their status.

    ``source_id`` is the stored row's ID, the one access grants name.
    ``stats.errors`` is the failed-document count of ``last_ingestion`` in
    ``progress``, the same source as ``Ingestion.counters.failed``. It is 0
    without a run. ``next_run_at`` is the next slot among the connection's active
    schedules, or ``None``.
    """
    return {
        "tenant_id": connection.tenant_id,
        "project_id": connection.project_id,
        "connection_id": connection.connection_id,
        "source_type": connection.source_type,
        "connection_ref": connection.ref,
        "source_id": connection.id,
        "name": connection.name,
        "credentials": credentials_view(connection.credentials),
        "config": dict(connection.config),
        "advanced": dict(connection.tuning),
        "status": connection.status,
        "last_ingestion": _last_ingestion(last_ingestion),
        "next_run_at": next_run_at,
        "stats": {
            "documents": documents,
            "chunks": None,
            "entities": None,
            "errors": (progress or {}).get("failed", 0),
        },
        "created_by": connection.created_by,
        "updated_by": connection.updated_by,
        "created_at": connection.created_at,
        "updated_at": connection.updated_at,
    }


def project_view(project: Project, *, connections: int, documents: int) -> dict[str, Any]:
    """Return the spec's ``Project`` object."""
    return {
        "project_id": project.id,
        "tenant_id": project.tenant_id,
        "project_name": project.name,
        "project_description": project.description or None,
        "connection_count": connections,
        "document_count": documents,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


@dataclass(frozen=True)
class IngestionLinks:
    """Operator UI addresses that a run's links point to.

    Attributes:
        temporal_ui_url: Base URL of the Temporal UI. Unset leaves that link empty.
        temporal_namespace: Temporal namespace that runs the workflows.
        grafana_url: Base URL of Grafana. Unset leaves that link empty.
    """

    temporal_ui_url: str | None
    temporal_namespace: str
    grafana_url: str | None

    def for_run(self, workflow_id: str, ingestion_id: str) -> dict[str, str]:
        """Return the spec's ``links`` object for one run."""
        temporal_base = (self.temporal_ui_url or "").rstrip("/")
        grafana_base = (self.grafana_url or "").rstrip("/")
        temporal = (
            f"{temporal_base}/namespaces/{self.temporal_namespace}/workflows/{workflow_id}"
            if temporal_base
            else ""
        )
        grafana = (
            f"{grafana_base}/d/harborrag-ingestion?var-run={ingestion_id}" if grafana_base else ""
        )
        return {"temporal": temporal, "grafana": grafana, "langfuse": ""}


@dataclass(frozen=True)
class IngestionViewOptions:
    """What a caller knows about a run beyond its durable task.

    Attributes:
        progress: Result counts by status from the run registry; ``None`` for none.
        failure_stages: Failed-document counts by internal failure step; ``None`` for none.
        triggered_by: Principal ID, when the caller knows it.
        principal_type: Principal type, when the caller knows it.
        mode: Run mode, when the caller knows it.
        links: Operator UI addresses. Without them every link is empty.
    """

    progress: Mapping[str, int] | None = None
    failure_stages: Mapping[str, int] | None = None
    triggered_by: str | None = None
    principal_type: str | None = None
    mode: str | None = None
    links: IngestionLinks | None = None


def ingestion_view(
    task: IngestionTask,
    *,
    connection: Connection | None,
    options: IngestionViewOptions = IngestionViewOptions(),
) -> dict[str, Any]:
    """Return the spec's ``Ingestion`` object for a durable task.

    Args:
        task: The durable run.
        connection: Its connection. ``None`` when deleted, then IDs come from the stored
            source key.
        options: Counts, principal, mode and links the caller knows about the run.

    Returns:
        The ``Ingestion`` object, ready to serialize.
    """
    counts = dict(options.progress or {})
    summary = task.summary
    request = task.request
    if connection is not None:
        tenant_id, project_id, connection_id = (
            connection.tenant_id,
            connection.project_id,
            connection.connection_id,
        )
    else:
        tenant_id = str(request.get("tenant_id") or "")
        project_id, _, connection_id = str(request.get("connection_id") or "").rpartition("/")
    kind = RunKind.of(request)
    workflow_id = kind.workflow_id(task.task_id)
    counters = ingestion_counters(task, counts)
    connection_revision = _connection_revision(request)
    error_code = summary.get("error_code")
    return {
        "ingestion_id": task.task_id,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "connection_id": connection_id,
        "mode": options.mode or ("force" if request.get("force_reprocess") else "incremental"),
        "status": ingestion_status(task.status),
        "counters": counters,
        "stages": stage_progress(
            total=counters["discovered"] - counters["skipped"],
            published=counters["processed"],
            failures=options.failure_stages or {},
        ),
        "error_category": error_code,
        "error_message": public_failure_detail(error_code, summary.get("error_detail")),
        "triggered_by": {
            "principal_type": options.principal_type or str(request.get("actor_type") or "user"),
            "principal_id": options.triggered_by
            or str(request.get("actor") or summary.get("actor") or ""),
        },
        "settings_revision": str(request.get("settings_revision") or connection_revision or ""),
        "connection_revision": connection_revision,
        "workflow_id": workflow_id,
        "run_id": task.task_id,
        "trace_id": "",
        "links": (options.links or IngestionLinks(None, "", None)).for_run(
            workflow_id, task.task_id
        ),
        "created_at": task.submitted_at,
        "finished_at": task.completed_at,
    }


def _connection_revision(request: Mapping[str, object]) -> str | None:
    """Return the fingerprint of the connection version a run started from, if it stored one.

    It changes only with the connection's credentials, config or advanced settings. A retry
    run stores none: each of its documents keeps the connection version of the original run.
    """
    fingerprint = request.get("configuration_fingerprint")
    return fingerprint if isinstance(fingerprint, str) and fingerprint else None


def _last_ingestion(task: IngestionTask | None) -> dict[str, Any] | None:
    """Reduce the latest run to ``{ingestion_id, status, finished_at}``."""
    if task is None:
        return None
    finished: datetime | None = task.completed_at
    return {
        "ingestion_id": task.task_id,
        "status": _INGESTION_STATUS.get(task.status, "queued"),
        "finished_at": finished,
    }


def ingestion_status(state: IngestionTaskState) -> str:
    """Return the spec's lowercase ``Ingestion`` status of a durable task state."""
    return _INGESTION_STATUS.get(state, "queued")


def ingestion_counters(task: IngestionTask, progress: Mapping[str, int]) -> dict[str, int]:
    """Return a durable task's ``Ingestion`` counters from its result counts.

    Items skipped at discovery count in ``discovered`` as well as ``skipped``.
    The total is then right from the first progress event, and
    ``processed + skipped + failed`` reaches it only when every document is done.

    Args:
        task: The durable run.
        progress: Result counts by status from the run registry.

    Returns:
        ``discovered``, ``processed``, ``skipped`` and ``failed`` for the run.
    """
    summary = task.summary
    request = task.request
    discovered = _count(summary, "discovered")
    document_ids = request.get("document_ids")
    if RunKind.of(request) is RunKind.RETRY and not discovered and isinstance(document_ids, list):
        discovered = len(document_ids)
    discovery_skipped = discovery_skipped_count(summary)
    processed = progress.get("published", 0)
    skipped = progress.get("unchanged", 0) + progress.get("skipped", 0) + discovery_skipped
    failed = progress.get("failed", 0)
    return {
        "discovered": max(discovered + discovery_skipped, processed + skipped + failed),
        "processed": processed,
        "skipped": skipped,
        "failed": failed,
    }


def _count(summary: Mapping[str, Any], key: str) -> int:
    """Read an integer counter from a task summary."""
    value = summary.get(key, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


class ConnectionViewRuns(Protocol):
    """The run registry reads a connection view needs."""

    async def latest_for_connection(
        self, *, tenant_id: str, connection_id: str
    ) -> IngestionTask | None:
        """Return the connection's latest submitted run, or ``None`` when it has none."""

    async def progress(self, task_id: str) -> dict[str, int]:
        """Return the run's document counts by result status."""

    async def progress_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """Return the document counts by result status for each of ``task_ids``."""

    async def connection_document_count(self, *, tenant_id: str, connection_id: str) -> int:
        """Count the documents the connection's runs have recorded."""


async def read_connection_views(
    runs: ConnectionViewRuns,
    connections: Sequence[Connection],
    *,
    batch: bool,
    next_runs: Mapping[tuple[str, str], datetime] | None = None,
) -> list[dict[str, Any]]:
    """Return each connection's ``Connection`` view with its latest run and counts.

    Args:
        runs: Run registry the latest runs, their result counts and document counts come from.
        connections: Connections to view.
        batch: Read the result counts of all latest runs in one query.
        next_runs: Next scheduled run by ``(project_id, connection_id)``; a connection
            missing here has none.

    Returns:
        One ``Connection`` object per connection, in the order given.
    """
    scheduled = next_runs or {}
    latest = [
        await runs.latest_for_connection(
            tenant_id=connection.tenant_id, connection_id=connection.source_key
        )
        for connection in connections
    ]
    ids = [task.task_id for task in latest if task is not None]
    batched = await runs.progress_for_tasks(ids) if batch and ids else {}
    views = []
    for connection, task in zip(connections, latest, strict=True):
        progress = None
        if task is not None:
            progress = batched.get(task.task_id) if batch else await runs.progress(task.task_id)
        documents = await runs.connection_document_count(
            tenant_id=connection.tenant_id, connection_id=connection.source_key
        )
        views.append(
            connection_view(
                connection,
                last_ingestion=task,
                progress=progress,
                documents=documents,
                next_run_at=scheduled.get((connection.project_id, connection.connection_id)),
            )
        )
    return views
