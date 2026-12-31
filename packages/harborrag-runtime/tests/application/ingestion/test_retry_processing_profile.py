"""A retry is refused up front when this deployment would now process its run differently."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

import pytest
import pytest_asyncio
from runtime_ingestion.connection_support import project_row

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_core.config_store import (
    EffectiveSettings,
    SettingsLevel,
    SettingsSnapshot,
    resolve_effective,
)
from harborrag_core.contracts.errors import HarborUnavailableError, IngestionRetryConflictError
from harborrag_core.domain.connection import Connection, ConnectionBuilder
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.ingestion import IngestionTask, IngestionTaskState, TaskDocumentResult
from harborrag_core.ingestion.run_contracts import (
    PreparedSourceSubmission,
    RetiredParserSettingsError,
    SourceSubmission,
)
from harborrag_core.schemas.ids import DocumentId
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
)
from harborrag_engine.ingestion.chunking import ChunkingConfig
from harborrag_engine.ingestion.models import IngestionCreateCommand
from harborrag_runtime.application.composition.factories import AppServiceFactories
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.application.ingestion.ports import SourceInputBuilder
from harborrag_runtime.composition import CompositionRoot, ControlPlaneRepositories
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config_store.defaults import registry_for
from harborrag_runtime.execution.gateway import prepare_configured_source_submission
from harborrag_runtime.execution.task_registry import IngestionTaskRegistry
from harborrag_runtime.testing.connection_fakes import FakeSecrets, fake_control_plane

from ..application_fixtures import FakeTemporalClient, public_ingestion_source_input

pytestmark = pytest.mark.unit

_TENANT = "acme"
_CUSTOM_CHUNKING = ChunkingConfig(create_route_chunks=False)
_SKIPPED_EVENT = "ingestion.retry_processing_check_skipped"


@dataclass
class _ConnectionSettings:
    """Config provider whose connection overrides a test edits between runs."""

    overrides: dict[str, object] = field(default_factory=dict)
    unavailable: bool = False

    async def snapshot(self, tenant_id: str) -> SettingsSnapshot:
        if self.unavailable:
            raise HarborUnavailableError("settings store is unreachable")
        return SettingsSnapshot(tenant_id, 1, {"connection:demo/docs": self.overrides})

    async def effective(self, tenant_id: str, level: SettingsLevel) -> EffectiveSettings:
        return resolve_effective(
            registry_for(RuntimeSettings()), await self.snapshot(tenant_id), level
        )

    def invalidate(self, tenant_id: str | None = None) -> None:
        return None


@dataclass
class _Deployment:
    """One database that differently configured API processes share, as across a restart."""

    control: IngestionControlPlaneDatabase
    temporal: FakeTemporalClient
    plane: ControlPlaneRepositories
    connection_settings: _ConnectionSettings
    settings: RuntimeSettings

    def service(
        self,
        *,
        chunking: ChunkingConfig | None = None,
        source_input_builder: SourceInputBuilder | None = None,
    ) -> AppService:
        """Start an API process over the shared database."""

        async def client(_settings: RuntimeSettings) -> FakeTemporalClient:
            return self.temporal

        async def registry(_settings: RuntimeSettings) -> IngestionTaskRegistry:
            return IngestionTaskRegistry(self.control)

        return AppService(
            CompositionRoot(control_plane=self.plane, mode="test"),
            settings=self.settings,
            factories=AppServiceFactories(
                client=client,
                task_registry=registry,
                source_input_builder=source_input_builder,
                source_preparation=partial(
                    prepare_configured_source_submission, chunking_config=chunking
                ),
            ),
        )

    async def failed_run(self, service: AppService) -> str:
        """Submit a run through ``service`` and finish it with one retryable failure."""
        accepted = await service.submit(
            IngestionCreateCommand(
                tenant_id=_TENANT,
                connection_id="docs",
                force_reprocess=False,
                public_request={"connection_id": "docs"},
            ),
            idempotency_key=None,
        )
        return await self.fail(str(accepted["task_id"]))

    async def failed_copy(self, task_id: str, **request_changes: object) -> str:
        """Store a failed copy of a run whose request differs, as another release wrote it."""
        original = await self.task(task_id)
        request = {**original.request, **request_changes}
        copy = original.model_copy(
            update={
                "task_id": f"{task_id}-copy",
                "status": IngestionTaskState.PENDING,
                "request": {key: value for key, value in request.items() if value is not None},
            }
        )
        await self.control.tasks.create(copy)
        return await self.fail(copy.task_id)

    async def fail(self, task_id: str) -> str:
        """Finish a pending run with one retryable failure."""
        await self.control.tasks.transition(task_id, IngestionTaskState.RUNNING)
        await self.control.tasks.record_document_result(
            TaskDocumentResult(
                task_id=task_id,
                document_id=DocumentId("document:one"),
                status="failed",
                result={
                    "safe_error_code": "vector_write_failed",
                    "failure_stage": "WriteVectorProjection",
                    "retryable": True,
                },
            )
        )
        await self.control.tasks.finalize(
            task_id, IngestionTaskState.FAILED, summary={"stage": "COMPLETED", "failed": 1}
        )
        return task_id

    async def task(self, task_id: str) -> IngestionTask:
        """Return a stored run."""
        task = await self.control.tasks.get(task_id)
        assert task is not None
        return task

    async def run_ids(self) -> set[str]:
        """Return the ID of every stored run."""
        page = await self.control.tasks.list_tasks()
        return {task.task_id for task in page.items}


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[_Deployment]:
    parsers = tmp_path / "parsers.yaml"
    parsers.write_text(
        "version: 1\nparsers: {pdf: {parser: pdf, settings: {profile: fast}}}\n", encoding="utf-8"
    )
    connection_settings = _ConnectionSettings()
    plane = replace(
        fake_control_plane([project_row(tenant_id=_TENANT, project_id="demo")], FakeSecrets()),
        config=connection_settings,
    )
    await plane.connections.put(_connection())
    control = IngestionControlPlaneDatabase(
        SQLAlchemyDBClient(
            backend="sqlite",
            url=f"sqlite+aiosqlite:///{tmp_path / 'ingestion.db'}",
            pool_size=None,
            max_overflow=None,
            pool_recycle_seconds=1_800,
            echo=False,
        ),
        create_schema=True,
    )
    await control.connect()
    try:
        yield _Deployment(
            control=control,
            temporal=FakeTemporalClient(),
            plane=plane,
            connection_settings=connection_settings,
            settings=RuntimeSettings(
                tenant_id=_TENANT,
                parser_config_path=parsers,
                connector_config_path=tmp_path / "connectors.yaml",
            ),
        )
    finally:
        await control.close()


def _connection() -> Connection:
    return (
        ConnectionBuilder.for_new(tenant_id=_TENANT, project_id="demo", connection_id="docs")
        .source_type("local")
        .source_key("docs")
        .config({"source_path": "/data/sources"})
        .build()
    )


@pytest.mark.asyncio
async def test_retry_of_a_run_with_an_outdated_profile_is_refused_and_registers_nothing(
    deployment: _Deployment,
) -> None:
    task_id = await deployment.failed_run(deployment.service())
    reconfigured = deployment.service(chunking=_CUSTOM_CHUNKING)

    with pytest.raises(IngestionRetryConflictError) as refused:
        await reconfigured.retry_failures(task_id=task_id, document_ids=[])

    assert refused.value.error_code == "invalid_state"
    assert "(chunk_strategy)" in str(refused.value)
    assert "Start a new ingestion of the connection" in str(refused.value)
    assert deployment.temporal.retries == []
    assert await deployment.run_ids() == {task_id}


@pytest.mark.asyncio
async def test_retry_of_a_run_stored_before_a_profile_field_existed_names_that_field(
    deployment: _Deployment,
) -> None:
    service = deployment.service()
    current = await deployment.failed_run(service)
    processing = dict((await deployment.task(current)).request["processing"])
    del processing["vector_projection_schema"]
    task_id = await deployment.failed_copy(current, processing=processing)

    with pytest.raises(IngestionRetryConflictError, match=r"\(vector_projection_schema\)"):
        await service.retry_failures(task_id=task_id, document_ids=[])

    assert deployment.temporal.retries == []


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"retired_field": "v1"}])
async def test_retry_of_a_run_with_the_current_profile_is_accepted(
    deployment: _Deployment, extra: dict[str, str]
) -> None:
    service = deployment.service()
    current = await deployment.failed_run(service)
    processing = dict((await deployment.task(current)).request["processing"])
    task_id = await deployment.failed_copy(current, processing={**processing, **extra})

    accepted = await service.retry_failures(task_id=task_id, document_ids=[])

    assert accepted["accepted_document_count"] == 1
    assert [retry.original_task_id for retry in deployment.temporal.retries] == [task_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pinned", "edited"),
    [({"chunking.max_tokens": 256}, {}), ({}, {"chunking.max_tokens": 256})],
)
async def test_retry_ignores_connection_settings_edited_after_the_run(
    deployment: _Deployment, pinned: dict[str, object], edited: dict[str, object]
) -> None:
    service = deployment.service()
    deployment.connection_settings.overrides = pinned
    task_id = await deployment.failed_run(service)
    deployment.connection_settings.overrides = edited

    await service.retry_failures(task_id=task_id, document_ids=[])

    assert len(deployment.temporal.retries) == 1


@pytest.mark.asyncio
async def test_retry_is_accepted_on_a_deployment_with_custom_chunking(
    deployment: _Deployment,
) -> None:
    service = deployment.service(chunking=_CUSTOM_CHUNKING)
    task_id = await deployment.failed_run(service)

    await service.retry_failures(task_id=task_id, document_ids=[])

    assert len(deployment.temporal.retries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "deleting", "no_longer_valid", "settings_down"])
async def test_an_outdated_run_is_refused_whatever_happened_to_its_connection(
    deployment: _Deployment, change: str
) -> None:
    """The run keeps its own connection revision and settings, so the live ones do not matter."""
    task_id = await deployment.failed_run(deployment.service())
    connections = FakeConnectionRepository()
    if change == "deleting":
        await connections.put(replace(_connection(), status="deleting"))
    elif change == "no_longer_valid":
        await connections.put(replace(_connection(), config={"retired_option": True}))
    if change == "settings_down":
        deployment.connection_settings.unavailable = True
    else:
        deployment.plane = replace(deployment.plane, connections=connections)

    with pytest.raises(IngestionRetryConflictError, match="chunk_strategy"):
        await deployment.service(chunking=_CUSTOM_CHUNKING).retry_failures(
            task_id=task_id, document_ids=[]
        )

    assert await deployment.run_ids() == {task_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["connection_revision", "revision_store", "chunking_file"])
async def test_retry_goes_ahead_when_the_current_profile_cannot_be_determined(
    deployment: _Deployment, missing: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    task_id = await deployment.failed_run(deployment.service())
    if missing == "chunking_file":
        deployment.settings = deployment.settings.model_copy(
            update={"chunking_config_path": tmp_path / "absent.yaml"}
        )
    else:
        revisions = FakeConnectionRevisionRepository() if missing == "connection_revision" else None
        deployment.plane = replace(deployment.plane, connection_revisions=revisions)

    await deployment.service(chunking=_CUSTOM_CHUNKING).retry_failures(
        task_id=task_id, document_ids=[]
    )

    assert len(deployment.temporal.retries) == 1
    assert _SKIPPED_EVENT in caplog.text


@pytest.mark.asyncio
async def test_retry_reports_an_unreachable_connection_store(deployment: _Deployment) -> None:
    """An outage is not a reason to accept a retry that may be outdated."""
    task_id = await deployment.failed_run(deployment.service())

    class _Unreachable(FakeConnectionRevisionRepository):
        async def get(self, *, tenant_id: str, fingerprint: str) -> ConnectionSnapshot | None:
            raise HarborUnavailableError("control plane is unreachable")

    deployment.plane = replace(deployment.plane, connection_revisions=_Unreachable())

    with pytest.raises(HarborUnavailableError):
        await deployment.service().retry_failures(task_id=task_id, document_ids=[])

    assert deployment.temporal.retries == []


@pytest.mark.asyncio
async def test_retry_of_a_run_that_stored_no_profile_is_accepted(
    deployment: _Deployment, caplog: pytest.LogCaptureFixture
) -> None:
    current = await deployment.failed_run(deployment.service())
    task_id = await deployment.failed_copy(current, processing=None)

    await deployment.service(chunking=_CUSTOM_CHUNKING).retry_failures(
        task_id=task_id, document_ids=[]
    )

    assert len(deployment.temporal.retries) == 1
    assert _SKIPPED_EVENT in caplog.text


@pytest.mark.asyncio
async def test_retry_of_a_retry_run_is_accepted_while_its_root_profile_is_current(
    deployment: _Deployment, caplog: pytest.LogCaptureFixture
) -> None:
    service = deployment.service()
    root = await deployment.failed_run(service)
    first = await service.retry_failures(task_id=root, document_ids=[])
    retry_id = await deployment.fail(str(first["retry_task_id"]))

    await service.retry_failures(task_id=retry_id, document_ids=[])

    assert [retry.original_task_id for retry in deployment.temporal.retries] == [root, retry_id]
    assert _SKIPPED_EVENT not in caplog.text


@pytest.mark.asyncio
async def test_retry_of_a_retry_run_is_refused_once_its_root_profile_is_outdated(
    deployment: _Deployment,
) -> None:
    service = deployment.service()
    root = await deployment.failed_run(service)
    first = await service.retry_failures(task_id=root, document_ids=[])
    retry_id = await deployment.fail(str(first["retry_task_id"]))

    with pytest.raises(IngestionRetryConflictError, match="chunk_strategy"):
        await deployment.service(chunking=_CUSTOM_CHUNKING).retry_failures(
            task_id=retry_id, document_ids=[]
        )

    assert await deployment.run_ids() == {root, retry_id}


@pytest.mark.asyncio
async def test_a_deployment_with_its_own_source_input_builder_leaves_the_check_to_the_worker(
    deployment: _Deployment,
) -> None:
    async def own_builder(
        settings: RuntimeSettings, submission: SourceSubmission
    ) -> PreparedSourceSubmission:
        prepared = await public_ingestion_source_input(settings, submission)
        return replace(prepared, connector_name="docs", connection_id="docs")

    service = deployment.service(source_input_builder=own_builder)
    task_id = await deployment.failed_run(service)

    await service.retry_failures(task_id=task_id, document_ids=[])

    assert len(deployment.temporal.retries) == 1


@pytest.mark.asyncio
async def test_a_run_with_retired_parser_settings_keeps_its_own_refusal(
    deployment: _Deployment,
) -> None:
    current = await deployment.failed_run(deployment.service())
    task_id = await deployment.failed_copy(
        current, run_settings={"settings_revision": "rev_1", "ocr_enabled": False}
    )

    with pytest.raises(RetiredParserSettingsError):
        await deployment.service(chunking=_CUSTOM_CHUNKING).retry_failures(
            task_id=task_id, document_ids=[]
        )

    assert deployment.temporal.retries == []
