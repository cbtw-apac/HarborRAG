"""Source task registration behavior."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from temporalio.converter import DataConverter

from harborrag_adapters.repositories.database.control_plane.migrations import head_revision
from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_core.contracts.errors import HarborConflictError, HarborValidationError
from harborrag_core.ingestion import IngestionTaskState
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.run_contracts import PreparedSourceSubmission, RunSettings
from harborrag_core.ingestion.source_query import ProcessingProfileInput, SourceQuery
from harborrag_engine.ingestion.recovery import source_from_task
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.ingestion.source.tasks import pending_source_task
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.execution.source_conversion import to_source_request
from harborrag_runtime.execution.task_registry import (
    IngestionTaskRegistry,
)
from harborrag_runtime.ingestion import SourceIngestionService
from harborrag_runtime.temporal.gateway import to_temporal_source
from harborrag_runtime.temporal.schemas import SourceIngestionInput

from ...fixtures.release import (
    build_control_plane,
    build_dependencies,
    build_relation_repair_service,
    build_release_resources,
)

pytestmark = pytest.mark.unit

ACTOR_KEYS = ("actor", "actor_type")
LABELS = SourceLabels("tenant-1", "default", "src_0000000000000000000000000000a11a")


def _source() -> SourceIngestionInput:
    return SourceIngestionInput(
        task_id="task-1",
        tenant_id="tenant-1",
        connector_name="local-docs",
        connector_type="local",
        connection_id="local-docs",
        source_scope_id="engineering-docs",
        configuration_fingerprint="config-v1",
        processing=ProcessingProfileInput(
            parser_profile="parser-v1",
            normalizer_version="normalizer-v1",
            chunk_strategy="chunks-v1",
            dense_encoder_profile="dense-v1",
            sparse_encoder_profile="sparse-v1",
            graph_projection_version="graph-v1",
        ),
        query=SourceQuery(
            path="guides",
            pattern="*.md",
            limit=5,
            filters_json='{"labels":["release"]}',
        ),
    )


@pytest.mark.asyncio
async def test_registry_persists_pending_task_before_temporal_submission() -> None:
    """Registration stores the scope and a PENDING task row before any workflow starts."""
    source_scans = SimpleNamespace(register_scope=AsyncMock())
    tasks = SimpleNamespace(register=AsyncMock())
    control = SimpleNamespace(
        source_scans=source_scans,
        tasks=tasks,
        close=AsyncMock(),
    )
    registry = IngestionTaskRegistry(control)

    await registry.register(_source())

    source_scans.register_scope.assert_awaited_once_with(
        tenant_id="tenant-1",
        source_scope_id="engineering-docs",
        connector_type="local",
        connection_id="local-docs",
        configuration_fingerprint="config-v1",
    )
    task = tasks.register.await_args.args[0]
    assert task.status == IngestionTaskState.PENDING
    assert task.request["tenant_id"] == "tenant-1"
    assert task.request["query"]["path"] == "guides"
    assert task.request["query"]["filters"] == {"labels": ["release"]}
    assert task.request["processing"]["dense_encoder_profile"] == "dense-v1"
    assert tasks.register.await_args.kwargs == {
        "idempotency_key": None,
        "request_hash": None,
    }

    await registry.close()
    control.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_dev_registry_brings_the_control_database_to_the_migration_head(
    tmp_path: Path,
) -> None:
    """Tables created outside Alembic are never stamped, so the next migration fails."""
    dsn = f"sqlite+aiosqlite:///{tmp_path}/control.db"

    registry = await IngestionTaskRegistry.connect(RuntimeSettings(env="dev", control_db_url=dsn))
    await registry.close()

    with closing(sqlite3.connect(tmp_path / "control.db")) as connection:
        revisions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    assert revisions == [(head_revision(dsn),)]


def _api_submission(*, labels: SourceLabels | None = LABELS) -> PreparedSourceSubmission:
    """Return a run the API prepared, labelled with ``labels``."""
    return PreparedSourceSubmission(
        task_id="run-1",
        tenant_id="tenant-1",
        connector_name="jira-main",
        connector_type="jira",
        connection_id="default/jira-main",
        source_scope_id="jira-scope",
        configuration_fingerprint="config-v1",
        processing=ProcessingProfileInput(
            parser_profile="parser-v1",
            normalizer_version="normalizer-v1",
            chunk_strategy="chunks-v1",
            dense_encoder_profile="dense-v1",
            sparse_encoder_profile="sparse-v1",
            graph_projection_version="graph-v1",
        ),
        query=SourceQuery(
            updated_after="2026-11-01T08:30:00+00:00",
            filters_json='{"projects":["OPS"]}',
        ),
        run_settings=RunSettings("rev_3", chunk_max_tokens=1200),
        labels=labels,
    )


def _as_worker_receives(source: PreparedSourceSubmission) -> SourceIngestionInput:
    """Send ``source`` through the Temporal payload converter the workflow input uses."""
    converter = DataConverter.default.payload_converter
    (decoded,) = converter.from_payloads(
        converter.to_payloads([to_temporal_source(source)]), [SourceIngestionInput]
    )
    return decoded


async def _worker_begins_discovery(
    control: IngestionControlPlaneDatabase, source: SourceIngestionInput
) -> None:
    await _source_service(control).begin_discovery(to_source_request(source))


def _source_service(control: IngestionControlPlaneDatabase) -> SourceIngestionService:
    resources = build_release_resources(control)
    dependencies = build_dependencies(resources)
    return SourceIngestionService(
        control=control,
        documents=DocumentReleaseService(dependencies),
        relations=build_relation_repair_service(resources, dependencies),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("labels", [LABELS, None], ids=["labelled", "unlabelled"])
async def test_worker_runs_an_api_started_run_that_records_its_actor(
    tmp_path: Path, labels: SourceLabels | None
) -> None:
    """The worker re-registers an API-started run as the same task, labelled or not."""
    async with build_control_plane(tmp_path) as control:
        registry = IngestionTaskRegistry(control)
        source = _api_submission(labels=labels)
        await registry.register(source, actor="dev", actor_type="user")

        await _worker_begins_discovery(control, _as_worker_receives(source))

        task = await control.tasks.get("run-1")
        assert task is not None
        assert task.status is IngestionTaskState.RUNNING
        assert (task.request["actor"], task.request["actor_type"]) == ("dev", "user")


@pytest.mark.asyncio
async def test_retry_run_registered_again_without_its_actor_is_the_same_run(
    tmp_path: Path,
) -> None:
    """A retry row registered again without who started it matches the stored row."""
    async with build_control_plane(tmp_path) as control:
        registry = IngestionTaskRegistry(control)
        original = (await registry.register(_api_submission())).task
        retry = await registry.register_retry(
            retry_task_id="retry-1",
            original=original,
            document_ids=["doc-1"],
            actor="dev",
            actor_type="user",
        )
        anonymous = {
            key: value for key, value in retry.task.request.items() if key not in ACTOR_KEYS
        }

        again = await control.tasks.register(retry.task.model_copy(update={"request": anonymous}))

        assert again.created is False
        assert again.task.request["actor"] == "dev"


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True], ids=["queued", "running"])
async def test_cancelling_a_retry_run_records_it_cancelled_and_keeps_its_summary(
    tmp_path: Path, *, started: bool
) -> None:
    """Cancelling a queued or running retry run marks it CANCELLED and keeps its summary."""
    async with build_control_plane(tmp_path) as control:
        registry = IngestionTaskRegistry(control)
        original = (await registry.register(_api_submission())).task
        await registry.register_retry(
            retry_task_id="retry-1", original=original, document_ids=["doc-1"]
        )
        service = _source_service(control)
        if started:
            await service.begin_retry("retry-1", selected=1)

        await service.cancel("retry-1")

        task = await control.tasks.get("retry-1")
        assert task is not None
        assert task.status is IngestionTaskState.CANCELLED
        assert task.summary["cancelled_at_safe_boundary"] is True
        assert task.summary.get("discovered") == (1 if started else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "differ",
    [
        lambda source: replace(source, source_scope_id="other-scope"),
        lambda source: replace(source, query=replace(source.query, path="other/path")),
        lambda source: replace(source, labels=SourceLabels("tenant-1", "other", "src_other")),
    ],
    ids=["source_scope_id", "query", "labels"],
)
async def test_a_different_request_under_the_same_task_id_still_collides(
    tmp_path: Path, differ: Callable[[PreparedSourceSubmission], PreparedSourceSubmission]
) -> None:
    """A worker request that differs from the registered row is refused, labels included."""
    async with build_control_plane(tmp_path) as control:
        source = _api_submission()
        await IngestionTaskRegistry(control).register(source, actor="dev", actor_type="user")
        worker_request = to_source_request(_as_worker_receives(differ(source)))

        with pytest.raises(HarborConflictError, match="ingestion task identity collision"):
            await control.tasks.create(pending_source_task(worker_request))


@pytest.mark.acl
@pytest.mark.asyncio
async def test_task_row_round_trips_labels(tmp_path: Path) -> None:
    """Re-submission and recovery rebuild the run with the labels it was registered with.

    Mutant killed: ``pending_source_task`` leaves the labels out of the row, or
    ``source_from_task`` does not read them back. A re-delivered submission would then
    lose its labels.
    """
    prepared = _api_submission()
    worker_input = _as_worker_receives(prepared)

    rebuilt = source_from_task(pending_source_task(to_source_request(prepared)))
    async with build_control_plane(tmp_path) as control:
        await IngestionTaskRegistry(control).register(prepared)
        stored = await control.tasks.get("run-1")

    assert rebuilt.labels == prepared.labels == LABELS
    assert isinstance(worker_input.labels, SourceLabels)
    assert worker_input.labels == LABELS
    assert stored is not None
    assert source_from_task(stored).labels == LABELS


@pytest.mark.acl
def test_task_row_without_labels_rebuilds_as_none() -> None:
    """A task registered before labels existed rebuilds with no labels instead of failing.

    Mutant killed: ``source_from_task`` reads ``request["labels"]`` without a default.
    The ``KeyError`` would break the recovery of every in-flight task.
    """
    task = pending_source_task(to_source_request(_api_submission(labels=None)))

    assert "labels" not in task.request
    assert source_from_task(task).labels is None


@pytest.mark.acl
@pytest.mark.parametrize(
    "stored",
    [
        pytest.param("src_x", id="not-a-mapping"),
        pytest.param({"tenant_id": "tenant-1", "project_id": "default"}, id="no-source"),
        pytest.param(
            {"tenant_id": "tenant-2", "project_id": "default", "source_id": "src_x"},
            id="other-tenant",
        ),
    ],
)
def test_task_row_with_malformed_labels_is_refused(stored: object) -> None:
    """A task row whose labels are not a full mapping of its own tenant is refused.

    Mutants killed: a malformed value read as ``None``, which silently unlabels the run;
    the tenant check left to ``PreparedSourceSubmission``, whose bare ``ValueError``
    makes recovery retry the row on every pass.
    """
    task = pending_source_task(to_source_request(_api_submission()))
    broken = task.model_copy(update={"request": {**task.request, "labels": stored}})

    with pytest.raises(HarborValidationError, match="labels"):
        source_from_task(broken)


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_run_registered_before_labels_still_begins_discovery(tmp_path: Path) -> None:
    """An unlabelled in-flight run keeps its task identity when its worker begins.

    Mutant killed: ``pending_source_task`` writes ``"labels": None`` for an unlabelled
    request. The row registered before the deploy has no such key, so every in-flight
    run would fail with an identity collision instead of the labels check.
    """
    source = _api_submission(labels=None)
    task = pending_source_task(to_source_request(source))
    before_labels = {key: value for key, value in task.request.items() if key != "labels"}
    async with build_control_plane(tmp_path) as control:
        await control.tasks.register(task.model_copy(update={"request": before_labels}))

        await _worker_begins_discovery(control, _as_worker_receives(source))

        stored = await control.tasks.get("run-1")
        assert stored is not None
        assert stored.status is IngestionTaskState.RUNNING


@pytest.mark.asyncio
@pytest.mark.parametrize("ocr_enabled", [None, False])
async def test_worker_reregisters_only_compatible_pre_upgrade_tasks(
    tmp_path: Path, ocr_enabled: bool | None
) -> None:
    """Replay a pre-upgrade JSON submission against its original SQLite task."""
    source = _api_submission()
    request = to_source_request(source)
    task = pending_source_task(request)
    converter = DataConverter.default.payload_converter
    (payload,) = converter.to_payloads([to_temporal_source(source)])
    stored = json.loads(payload.data)
    stored["run_settings"].update(
        pdf_parser=None, max_pdf_pages=None, ocr_enabled=ocr_enabled, ocr_languages=None
    )
    original = task.model_copy(
        update={"request": {**task.request, "run_settings": stored["run_settings"]}}
    )
    (decoded,) = converter.from_payloads(converter.to_payloads([stored]), [SourceIngestionInput])
    async with build_control_plane(tmp_path) as control:
        await control.source_scans.register_scope(
            tenant_id=request.tenant_id,
            source_scope_id=request.source_scope_id,
            connector_type=request.connector_type.value,
            connection_id=request.connection_id,
            configuration_fingerprint=request.configuration_fingerprint,
        )
        await control.tasks.create(original)
        if ocr_enabled is None:
            await _worker_begins_discovery(control, decoded)
        else:
            with pytest.raises(HarborConflictError, match="identity collision"):
                await _worker_begins_discovery(control, decoded)
        saved = await control.tasks.get(source.task_id)
        assert saved is not None
        assert saved.request == original.request
        assert saved.status is (
            IngestionTaskState.RUNNING if ocr_enabled is None else IngestionTaskState.PENDING
        )
