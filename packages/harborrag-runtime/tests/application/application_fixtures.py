from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_core.contracts.events import HarborEvent
from harborrag_core.ingestion import IngestionTask, IngestionTaskState, TaskRegistration
from harborrag_core.ingestion.run_contracts import (
    IngestionRetryRequest,
    PreparedSourceSubmission,
    RunKind,
    SourceSubmission,
)
from harborrag_core.ingestion.source_query import ProcessingProfileInput
from harborrag_engine.ingestion.models import IngestionCreateCommand
from harborrag_runtime.application.composition.factories import AppServiceFactories
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.application.ingestion.service import IngestionApplicationService
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.execution.task_registry import IngestionTaskRegistry
from harborrag_runtime.ingestion_contracts import (
    IngestionExecutionReference,
    IngestionExecutionStatus,
)


class FakeRuntimeClient:
    """Record ingestion runtime calls and optionally fail every operation."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self._failure = failure
        self.workflow_paused = False

    def _record(self, name: str, *args: object) -> None:
        self.calls.append((name, args))
        if self._failure is not None:
            raise self._failure

    async def health(self) -> bool:
        self._record("health")
        return True

    async def start_ingestion(self, request):
        self._record("start_ingestion", request)
        return IngestionExecutionReference(request.task_id, "wf-1", "execution-1")

    async def result(self, run_id: str):
        self._record("result", run_id)
        return {"discovered": 2, "processed": 2}

    async def get_status(self, run_id: str):
        self._record("get_status", run_id)
        return IngestionExecutionStatus(
            task_id=run_id,
            status="PAUSED" if self.workflow_paused else "RUNNING",
            paused=self.workflow_paused,
            cancel_requested=False,
        )

    async def execution_status(self, run_id: str, kind: RunKind = RunKind.SOURCE) -> str:
        self._record("execution_status", run_id)
        return "running"

    async def get_progress(self, run_id: str):
        self._record("get_progress", run_id)
        return {"discovered": 2, "processed": 1}

    async def pause(self, run_id: str) -> None:
        self._record("pause", run_id)

    async def resume(self, run_id: str) -> None:
        self._record("resume", run_id)

    async def cancel(self, run_id: str, kind: RunKind = RunKind.SOURCE) -> None:
        self._record("cancel", run_id)


class FakeComposition:
    mode = "test"
    control_plane = None

    def __init__(self, diagnostics: object) -> None:
        self._diagnostics = diagnostics
        self.closed = False

    def diagnostics(self):
        return self._diagnostics

    async def aclose(self) -> None:
        self.closed = True


class FakeTaskRegistry:
    """In-memory task store covering what durable start, status and control need."""

    def __init__(self) -> None:
        self.registered: list[PreparedSourceSubmission] = []
        self.events: list[tuple[str, HarborEvent]] = []
        self.tasks: dict[str, IngestionTask] = {}
        self.summaries: list[tuple[str, dict[str, object]]] = []
        self.transitions: list[tuple[str, IngestionTaskState, dict[str, object]]] = []
        self.counts: dict[str, dict[str, int]] = {}

    async def register(self, source: PreparedSourceSubmission) -> TaskRegistration:
        self.registered.append(source)
        existing = self.tasks.get(source.task_id)
        if existing is not None:
            return TaskRegistration(existing, created=False)
        task = IngestionTask(
            task_id=source.task_id,
            source_scope_id=source.source_scope_id,
            status=IngestionTaskState.PENDING,
            request={
                "tenant_id": source.tenant_id,
                "connector_name": source.connector_name,
                "connector_type": source.connector_type,
                "connection_id": source.connection_id,
            },
        )
        self.tasks[task.task_id] = task
        return TaskRegistration(task, created=True)

    async def get(self, task_id: str) -> IngestionTask | None:
        return self.tasks.get(task_id)

    async def progress(self, task_id: str) -> dict[str, int]:
        return dict(self.counts.get(task_id, {}))

    async def update_summary(self, task_id: str, values: dict[str, object]) -> None:
        self.summaries.append((task_id, dict(values)))

    async def close_abandoned(
        self, task_id: str, state: IngestionTaskState, *, reason: str
    ) -> None:
        self.transitions.append((task_id, state, {"error_code": reason}))

    async def fail_if_unsubmitted(
        self,
        task_id: str,
        *,
        summary: dict[str, object],
    ) -> IngestionTaskState | None:
        task = self.tasks.get(task_id)
        if task is None:
            return None
        if task.status is not IngestionTaskState.PENDING or task.summary.get(
            "submission_state"
        ) in {"submitted", "executor", "submitting"}:
            return task.status
        self.transitions.append((task_id, IngestionTaskState.FAILED, dict(summary)))
        self.tasks[task_id] = task.model_copy(
            update={"status": IngestionTaskState.FAILED, "summary": dict(summary)}
        )
        return IngestionTaskState.FAILED

    async def cancel_if_unsubmitted(
        self, task_id: str, *, reason: str
    ) -> IngestionTaskState | None:
        task = self.tasks.get(task_id)
        if task is None:
            return None
        if task.status is not IngestionTaskState.PENDING or task.summary.get(
            "submission_state"
        ) in {"submitted", "executor"}:
            return task.status
        summary = {**task.summary, "error_code": reason}
        self.transitions.append((task_id, IngestionTaskState.CANCELLED, summary))
        self.tasks[task_id] = task.model_copy(
            update={"status": IngestionTaskState.CANCELLED, "summary": summary}
        )
        return IngestionTaskState.CANCELLED

    async def append_task_event(self, task_id: str, event: HarborEvent) -> HarborEvent:
        self.events.append((task_id, event))
        return event

    async def close(self) -> None:
        return None


def build_service(
    client: FakeRuntimeClient | None = None,
    *,
    diagnostics: object | None = None,
) -> tuple[AppService, FakeRuntimeClient, list[int]]:
    client = client or FakeRuntimeClient()
    factory_calls: list[int] = []

    async def factory(config):
        del config
        factory_calls.append(1)
        return client

    async def registry_factory(_settings: RuntimeSettings) -> FakeTaskRegistry:
        return FakeTaskRegistry()

    service = AppService(
        FakeComposition(diagnostics if diagnostics is not None else {"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            client=factory,
            source_input_builder=source_input,
            task_registry=registry_factory,
        ),
    )
    return service, client, factory_calls


async def source_input(
    _settings: RuntimeSettings,
    submission: SourceSubmission,
) -> PreparedSourceSubmission:
    return PreparedSourceSubmission(
        task_id=submission.task_id,
        tenant_id=submission.tenant_id,
        connector_name=submission.connector_name,
        connector_type="local",
        connection_id=submission.connection_id or submission.connector_name,
        source_scope_id=submission.source_scope_id or "scope-1",
        configuration_fingerprint="config-v1",
        processing=ProcessingProfileInput(
            parser_profile="parser-v1",
            normalizer_version="normalizer-v1",
            chunk_strategy="chunks-v1",
            dense_encoder_profile="dense-v1",
            sparse_encoder_profile="sparse-v1",
            graph_projection_version="graph-v1",
        ),
        query=submission.query,
        force_reprocess=submission.force_reprocess,
        batch_size=submission.batch_size if submission.batch_size is not None else 200,
        document_concurrency=(
            submission.document_concurrency if submission.document_concurrency is not None else 8
        ),
    )


class FakeTemporalClient:
    """Gateway double with one workflow per run kind, as Temporal addresses them.

    ``statuses`` describes source workflows and ``retry_statuses`` retry workflows; an
    exception there is raised by describe and by cancel.
    """

    def __init__(self) -> None:
        self.started: list[PreparedSourceSubmission] = []
        self.paused: list[str] = []
        self.resumed: list[str] = []
        self.cancelled: list[str] = []
        self.cancelled_retries: list[str] = []
        self.retries: list[IngestionRetryRequest] = []
        self.statuses: dict[str, str | Exception] = {}
        self.retry_statuses: dict[str, str | Exception] = {}

    async def execution_status(self, task_id: str, kind: RunKind = RunKind.SOURCE) -> str:
        statuses = self.retry_statuses if kind is RunKind.RETRY else self.statuses
        status = statuses.get(task_id, "running")
        if isinstance(status, Exception):
            raise status
        if status == "hang":
            await asyncio.sleep(60)
        return status

    async def start_ingestion(
        self, source: PreparedSourceSubmission
    ) -> IngestionExecutionReference:
        self.started.append(source)
        return IngestionExecutionReference(source.task_id, "internal", "internal-run")

    async def pause(self, task_id: str) -> None:
        self.paused.append(task_id)

    async def resume(self, task_id: str) -> None:
        self.resumed.append(task_id)

    async def cancel(self, task_id: str, kind: RunKind = RunKind.SOURCE) -> None:
        statuses = self.retry_statuses if kind is RunKind.RETRY else self.statuses
        status = statuses.get(task_id)
        if isinstance(status, Exception):
            raise status
        if kind is RunKind.RETRY:
            self.cancelled_retries.append(task_id)
            return
        self.cancelled.append(task_id)

    async def start_retry_failures(
        self,
        request: IngestionRetryRequest,
    ) -> IngestionExecutionReference:
        self.retries.append(request)
        return IngestionExecutionReference(request.retry_task_id, "internal", "internal-run")


async def public_ingestion_source_input(
    _settings: RuntimeSettings,
    submission: SourceSubmission,
) -> PreparedSourceSubmission:
    return PreparedSourceSubmission(
        task_id=submission.task_id,
        tenant_id=submission.tenant_id,
        connector_name="harborrag-workspace",
        connector_type="local",
        connection_id="harborrag-workspace",
        source_scope_id="scope-harborrag-workspace",
        configuration_fingerprint="connector-test",
        processing=ProcessingProfileInput(
            parser_profile="parser-v1",
            normalizer_version="normalizer-v1",
            chunk_strategy="chunk-v1",
            dense_encoder_profile="dense-v1",
            sparse_encoder_profile="sparse-v1",
            graph_projection_version="graph-v1",
        ),
    )


def public_ingestion_command(*, marker: str = "one") -> IngestionCreateCommand:
    return IngestionCreateCommand(
        tenant_id="ACME",
        connection_id="harborrag-workspace",
        force_reprocess=False,
        public_request={
            "connection_id": "harborrag-workspace",
            "tenant": "ACME",
            "marker": marker,
        },
    )


@pytest_asyncio.fixture
async def service_resources(
    tmp_path: Path,
) -> AsyncIterator[
    tuple[IngestionApplicationService, IngestionControlPlaneDatabase, FakeTemporalClient]
]:
    client = SQLAlchemyDBClient(
        backend="sqlite",
        url=f"sqlite+aiosqlite:///{tmp_path / 'ingestion-api.db'}",
        pool_size=None,
        max_overflow=None,
        pool_recycle_seconds=1_800,
        echo=False,
    )
    control = IngestionControlPlaneDatabase(client, create_schema=True)
    await control.connect()
    registry = IngestionTaskRegistry(control)
    temporal = FakeTemporalClient()
    identifiers = iter(
        (
            "00000000-0000-4000-8000-000000000001",
            "00000000-0000-4000-8000-000000000002",
            "00000000-0000-4000-8000-000000000003",
            "00000000-0000-4000-8000-000000000004",
            "00000000-0000-4000-8000-000000000005",
        )
    )

    async def runtime_client() -> FakeTemporalClient:
        return temporal

    async def task_store() -> IngestionTaskRegistry:
        return registry

    service = IngestionApplicationService(
        RuntimeSettings(tenant_id="default"),
        client_provider=runtime_client,
        task_store_provider=task_store,
        source_input_builder=public_ingestion_source_input,
        task_id_factory=lambda: next(identifiers),
    )
    try:
        yield service, control, temporal
    finally:
        await control.close()
