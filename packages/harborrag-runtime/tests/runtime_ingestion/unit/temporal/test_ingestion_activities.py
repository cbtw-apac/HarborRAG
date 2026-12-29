"""Unit coverage for the thin Temporal document and retry activity boundaries."""

from __future__ import annotations

from collections.abc import Awaitable, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from harborrag_core.ingestion import DocumentIngestionOutcome
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
    FakeProjectRepository,
)
from harborrag_engine.ingestion.source.models import PlannedDocuments
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config.temporal import TemporalRuntimeConfig
from harborrag_runtime.ingestion.connections import ConnectionResolver
from harborrag_runtime.temporal import ingestion_activities as activity_module
from harborrag_runtime.temporal import source_activities as source_activities_module
from harborrag_runtime.temporal.ingestion_activities import IngestionActivities
from harborrag_runtime.temporal.schemas import (
    DocumentFailureInput,
    DocumentIngestionInput,
    PreparedDocument,
    RawCaptureResult,
    ScheduledSourcePreparationInput,
    WorkflowArtifactReference,
    WorkflowExecutionControlInput,
)
from runtime_ingestion.connection_support import connection_row, label_resolver, project_row
from runtime_ingestion.recording_support import RecordingOperations

pytestmark = pytest.mark.whitebox


def _artifact() -> WorkflowArtifactReference:
    return WorkflowArtifactReference(
        bucket="artifacts",
        key="plans/task.json",
        sha256="a" * 64,
        byte_size=10,
        media_type="application/json",
    )


class RecordingObservability:
    """Activity observability double that records boundaries and metric calls."""

    def __init__(self) -> None:
        self.boundaries: list[str] = []
        self.records: list[tuple[str, tuple[object, ...]]] = []

    @contextmanager
    def boundary(self, name: str) -> Iterator[None]:
        """Record that an activity boundary named ``name`` was entered."""
        self.boundaries.append(name)
        yield

    def record_capture(self, *args: object) -> None:
        """Record a capture metric."""
        self.records.append(("capture", args))

    def record_prepared(self, *args: object) -> None:
        """Record a preparation metric."""
        self.records.append(("prepared", args))

    def record_chunking(self, *args: object) -> None:
        """Record a chunking metric."""
        self.records.append(("chunking", args))

    def record_publication(self, *args: object) -> None:
        """Record a publication metric."""
        self.records.append(("publication", args))

    def record_document_failure(self, *args: object) -> None:
        """Record a document failure metric."""
        self.records.append(("document_failure", args))

    def record_subprocess_outcome(self, *args: object) -> None:
        """Record a parser subprocess outcome metric."""
        self.records.append(("subprocess_outcome", args))


class FixedDocumentResolver:
    """Plan document resolver that returns the same planned document for every request.

    Args:
        planned: The planned document every lookup returns.
    """

    def __init__(self, planned: object) -> None:
        self.planned = planned

    async def get(self, request: object) -> object:
        """Return the fixed planned document."""
        del request
        return self.planned


class RecordingPlans:
    """Source plan repository double that records which of its methods were called.

    Args:
        planned: Planned documents every read returns.
    """

    def __init__(self, planned: tuple[object, ...]) -> None:
        self.planned = planned
        self.find_result: object | None = object()
        self.put_reference = object()
        self.calls: list[str] = []

    async def find(self, **kwargs: object) -> object | None:
        """Record the lookup and return ``find_result``."""
        del kwargs
        self.calls.append("find")
        return self.find_result

    async def get(self, reference: object, **kwargs: object) -> tuple[object, ...]:
        """Record the read and return the planned documents."""
        del reference, kwargs
        self.calls.append("get")
        return self.planned

    async def documents(self, reference: object, **kwargs: object) -> PlannedDocuments:
        """Record the read and return the planned documents as one page."""
        del reference, kwargs
        self.calls.append("documents")
        return PlannedDocuments.of(cast(Any, self.planned))

    async def put(self, **kwargs: object) -> object:
        """Record the write and return ``put_reference``."""
        del kwargs
        self.calls.append("put")
        return self.put_reference

    async def put_pages_and_index(self, **kwargs: object) -> object:
        """Record the paged write and return ``put_reference``."""
        del kwargs
        self.calls.append("put_pages_and_index")
        return self.put_reference


def _planned_document() -> SimpleNamespace:
    connector_type = SimpleNamespace(value="jira")
    request = SimpleNamespace(
        connector_name="jira-main",
        configuration_fingerprint="config-v1",
        source_identity=SimpleNamespace(connector_type=connector_type),
        processing=None,
        run_settings=None,
        labels=SourceLabels("tenant-1", "default", "src_0000000000000000000000000000a11a"),
    )
    return SimpleNamespace(document_id="doc-1", request=request)


def _build_activities() -> tuple[
    IngestionActivities,
    RecordingOperations,
    RecordingOperations,
    RecordingOperations,
    RecordingObservability,
    list[tuple[str, str]],
]:
    preparation = RecordingOperations(
        fetch_and_capture="capture-result",
        parse_and_normalize="prepared-stage",
        chunk_and_validate="chunk-statistics",
    )
    projections = RecordingOperations(
        publish_version=DocumentIngestionOutcome.PUBLISHED,
    )
    sources = RecordingOperations(
        record_published_document=DocumentIngestionOutcome.PUBLISHED,
        retry_one=DocumentIngestionOutcome.UNCHANGED,
    )
    connector_calls: list[tuple[str, str]] = []

    async def connector(
        *,
        tenant_id: str,
        task_id: str,
        configuration_fingerprint: str,
        run_settings: object = None,
    ) -> object:
        connector_calls.append((task_id, configuration_fingerprint))
        return "connector"

    runtime = SimpleNamespace(
        stages=SimpleNamespace(preparation=preparation, projections=projections),
        sources=sources,
        source_plans=RecordingPlans((_planned_document(),)),
        connector=connector,
    )
    activities = IngestionActivities(cast(Any, runtime))
    observability = RecordingObservability()
    activities._observability = cast(Any, observability)
    activities._documents = cast(Any, FixedDocumentResolver(_planned_document()))
    return activities, preparation, projections, sources, observability, connector_calls


@pytest.mark.asyncio
async def test_native_workflow_pause_controls_update_temporal_ui_execution_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause and unpause call the server's native controls with a stable request ID."""
    activities, *_ = _build_activities()
    workflow_service = SimpleNamespace(
        pause_workflow_execution=AsyncMock(
            side_effect=RPCError("not implemented", RPCStatusCode.UNIMPLEMENTED, b"")
        ),
        unpause_workflow_execution=AsyncMock(
            side_effect=RPCError("not implemented", RPCStatusCode.UNIMPLEMENTED, b"")
        ),
    )
    activities._temporal_client = SimpleNamespace(
        namespace="harborrag",
        workflow_service=workflow_service,
    )
    monkeypatch.setattr(
        source_activities_module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id="harborrag-source:task-1", activity_id="42"),
    )
    request = WorkflowExecutionControlInput(workflow_id="harborrag-source-batch:task-1:0")

    await activities.pause_workflow_execution(request)
    await activities.unpause_workflow_execution(request)

    pause = workflow_service.pause_workflow_execution.await_args.args[0]
    unpause = workflow_service.unpause_workflow_execution.await_args.args[0]
    assert pause.namespace == "harborrag"
    assert pause.workflow_id == request.workflow_id
    assert pause.request_id == "harborrag-source:task-1:42"
    assert unpause.namespace == "harborrag"
    assert unpause.workflow_id == request.workflow_id
    assert unpause.request_id == "harborrag-source:task-1:42"


@pytest.mark.asyncio
async def test_unpause_already_running_batch_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unpausing a batch that is not paused succeeds without an error."""
    activities, *_ = _build_activities()
    workflow_service = SimpleNamespace(
        unpause_workflow_execution=AsyncMock(
            side_effect=RPCError(
                "workflow is not paused",
                RPCStatusCode.FAILED_PRECONDITION,
                b"",
            )
        )
    )
    activities._temporal_client = SimpleNamespace(
        namespace="harborrag",
        workflow_service=workflow_service,
    )
    monkeypatch.setattr(
        source_activities_module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id="harborrag-source:task-1", activity_id="42"),
    )

    await activities.unpause_workflow_execution(
        WorkflowExecutionControlInput(workflow_id="harborrag-source-batch:task-1:0")
    )

    workflow_service.unpause_workflow_execution.assert_awaited_once()


@pytest.mark.asyncio
async def test_document_activities_delegate_every_stage_and_record_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each document activity calls its stage service and records the outcome."""
    heartbeat_details: list[object] = []

    async def heartbeat(operation: Awaitable[object], *, detail: object, **_kw: object) -> object:
        heartbeat_details.append(detail)
        return await operation

    monkeypatch.setattr(activity_module, "heartbeat_while", heartbeat)
    monkeypatch.setattr(activity_module, "last_heartbeat_detail", lambda: None)
    monkeypatch.setattr(activity_module, "to_capture_stage", lambda request: "capture-stage")
    monkeypatch.setattr(activity_module, "to_prepared_stage", lambda request: "prepared-stage")
    monkeypatch.setattr(
        activity_module,
        "to_raw_capture_result",
        lambda request, result: ("raw-result", request, result),
    )
    monkeypatch.setattr(
        activity_module,
        "to_prepared_document",
        lambda request, result: ("prepared-result", request, result),
    )

    activities, preparation, projections, sources, observer, connector_calls = _build_activities()
    document = DocumentIngestionInput("task-1", "tenant-1", "jira-main", _artifact(), 0)
    raw = RawCaptureResult(document, "doc-1", "version-1", "METADATA_ONLY")
    prepared = PreparedDocument(document, "doc-1", "version-1", "METADATA_ONLY")

    capture_result: object = await activities.fetch_and_capture_raw(document)
    assert capture_result == ("raw-result", document, "capture-result")
    parse_result: object = await activities.parse_and_normalize(raw)
    assert parse_result == ("prepared-result", document, "prepared-stage")
    for method_name in (
        "sync_content_units",
        "persist_canonical",
        "chunk_and_validate",
        "encode_chunks",
        "build_relations",
        "build_projections",
        "write_vector_projection",
        "write_graph_projection",
        "verify_projections",
    ):
        assert await getattr(activities, method_name)(prepared) is prepared
    assert await activities.publish_version(prepared) is DocumentIngestionOutcome.PUBLISHED
    await activities.record_document_failure(
        DocumentFailureInput(document, None, "parse_and_normalize", "ParserError")
    )
    await activities.record_document_failure(
        DocumentFailureInput(document, prepared, "chunk_and_validate", "ChunkError")
    )

    assert connector_calls == [("task-1", "config-v1")]
    assert heartbeat_details == [
        "fetch-and-capture",
        {
            "stage": "parse-and-normalize",
            "task_id": "task-1",
            "document_id": "doc-1",
            "document_index": 0,
            "mode": "in-process",
            "resumed": False,
            "prior_attempt_count": 0,
        },
        "sync-content-units",
        "persist-canonical",
        "chunk-and-validate",
        "encode-chunks",
        "build-relations",
        "build-projections",
        "write-vector-projection",
        "write-graph-projection",
        "verify-projections",
    ]
    assert {name for name, _, _ in preparation.calls} == {
        "fetch_and_capture",
        "parse_and_normalize",
        "sync_content_units",
        "persist_canonical",
        "chunk_and_validate",
        "encode_chunks",
        "record_failure",
    }
    assert {name for name, _, _ in projections.calls} == {
        "build_relations",
        "build_projections",
        "write_vector_projection",
        "write_graph_projection",
        "verify_projections",
        "publish_version",
    }
    assert [name for name, _, _ in sources.calls] == [
        "record_published_document",
        "record_failed_document",
        "record_failed_document",
    ]
    assert observer.boundaries[:2] == ["FetchAndCaptureRaw", "ParseAndNormalize"]
    assert observer.boundaries[-2:] == ["RecordDocumentFailure", "RecordDocumentFailure"]
    assert "PublishVersion" in observer.boundaries
    assert [name for name, _ in observer.records] == [
        "capture",
        "prepared",
        "chunking",
        "publication",
        "document_failure",
        "document_failure",
    ]


class FlakyGraphProjections:
    """Fails ``write_graph_projection`` once, like a Temporal-redelivered attempt.

    ``write_vector_projection`` always succeeds, mirroring the real pipeline where
    vector and graph writes are separate activities (``document_stage_catalog.py``):
    a graph-write failure only retries the graph-write activity, never replays the
    vector-write activity that already completed.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self._graph_write_attempts = 0

    async def write_vector_projection(self, *args: object) -> object:
        """Record the vector write and succeed."""
        self.calls.append(("write_vector_projection", args))
        return "prepared-stage"

    async def write_graph_projection(self, *args: object) -> object:
        """Record the graph write; fail the first attempt and succeed after."""
        self.calls.append(("write_graph_projection", args))
        self._graph_write_attempts += 1
        if self._graph_write_attempts == 1:
            raise ConnectionError("simulated transient graph-store failure")
        return "prepared-stage"


@pytest.mark.asyncio
async def test_graph_projection_retry_does_not_replay_the_vector_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replay runs only the failed activity with its original input.

    Temporal replays only the failed activity with its original input, not the sibling activity that
    already completed.
    """
    monkeypatch.setattr(activity_module, "to_prepared_stage", lambda request: "prepared-stage")

    activities, *_ = _build_activities()
    projections = FlakyGraphProjections()
    activities._runtime.stages.projections = projections
    document = DocumentIngestionInput("task-1", "tenant-1", "jira-main", _artifact(), 0)
    prepared = PreparedDocument(document, "doc-1", "version-1", "METADATA_ONLY")

    assert await activities.write_vector_projection(prepared) is prepared

    with pytest.raises(ConnectionError):
        await activities.write_graph_projection(prepared)

    assert await activities.write_graph_projection(prepared) is prepared

    assert [name for name, _ in projections.calls] == [
        "write_vector_projection",
        "write_graph_projection",
        "write_graph_projection",
    ]
    assert projections.calls[1][1] == projections.calls[2][1]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_publish_activity_passes_the_plan_request_to_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The publish activity hands the publication gate the request its plan entry holds.

    The gate checks that request's labels, so it must be the plan's own request.

    Mutant killed: the activity calling ``publish_version`` without the plan's request,
    or with a copy of it rebuilt without its labels.
    """
    monkeypatch.setattr(activity_module, "to_prepared_stage", lambda request: "prepared-stage")
    activities, _, projections, *_ = _build_activities()
    document = DocumentIngestionInput("task-1", "tenant-1", "jira-main", _artifact(), 0)

    await activities.publish_version(PreparedDocument(document, "doc-1", "version-1", "NEW"))

    planned = cast(FixedDocumentResolver, activities._documents).planned
    (publish_args,) = [args for name, args, _ in projections.calls if name == "publish_version"]
    assert len(publish_args) == 2
    assert publish_args[0] is planned.request
    assert publish_args[1] == "prepared-stage"


@pytest.mark.acl
@pytest.mark.asyncio
async def test_scheduled_preparation_with_invalid_mapping_is_non_retryable() -> None:
    """A scheduled firing whose connection maps to no project fails once, with its code.

    Mutant killed: the mapping error caught by the generic clause, which gives the
    type ``SourceMappingError`` instead of ``source_mapping_invalid``.
    """
    connections, revisions = FakeConnectionRepository(), FakeConnectionRevisionRepository()
    await connections.put(connection_row("local", config={"source_path": "/data/sources"}))
    foreign = project_row(tenant_id="tenant-2")
    runtime = SimpleNamespace(
        control=SimpleNamespace(
            source_scans=SimpleNamespace(has_running_scan=AsyncMock(return_value=False)),
            connection_records=SimpleNamespace(active_task=AsyncMock(return_value=None)),
        ),
        source_plans=None,
        connection_resolver=ConnectionResolver(
            connections,
            revisions,
            labels=label_resolver(connections, FakeProjectRepository({foreign.id: foreign})),
        ),
    )
    activities = IngestionActivities(
        cast(Any, runtime), settings=RuntimeSettings(), temporal_config=TemporalRuntimeConfig()
    )

    with pytest.raises(ApplicationError) as raised:
        await activities.prepare_scheduled_source(
            ScheduledSourcePreparationInput(
                task_id="scheduled-1", tenant_id="tenant-1", connection_id="docs"
            )
        )

    assert raised.value.type == "source_mapping_invalid"
    assert raised.value.non_retryable is True
    assert raised.value.message == "source mapping is invalid"
    assert revisions.revisions == {}
