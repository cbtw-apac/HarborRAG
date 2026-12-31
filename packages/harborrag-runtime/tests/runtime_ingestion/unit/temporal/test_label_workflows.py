"""Access labels reach publishing through the source, batch and document workflows.

The three workflows are the real ones, on a time-skipping Temporal server, and so is
discovery, which writes the run's plan. Capture and parse are stubs. The publish stub
resolves its plan entry through ``PlanDocumentResolver``, as the real activity does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError, WorkflowHandle, WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from harborrag_adapters.repositories.object_store import (
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
    MemoryObjectStore,
)
from harborrag_core.ingestion import DocumentIngestionOutcome
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.source_query import ProcessingProfileInput
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_engine.ingestion.source.models import PlannedDocumentRelease
from harborrag_runtime.ingestion import SourceIngestionService, SourcePlanRepository
from harborrag_runtime.ingestion.connections import ConnectionHealth
from harborrag_runtime.temporal.conversion import to_artifact_reference
from harborrag_runtime.temporal.document_workflow import DocumentIngestionWorkflow
from harborrag_runtime.temporal.failure_handling import terminal_failure_code
from harborrag_runtime.temporal.ingestion_activities import IngestionActivities
from harborrag_runtime.temporal.maintenance_schemas import ProjectionCleanupResult
from harborrag_runtime.temporal.plan_resolver import PlanDocumentResolver
from harborrag_runtime.temporal.schemas import (
    DocumentFailureInput,
    DocumentIngestionInput,
    PreparedDocument,
    RawCaptureResult,
    SourceFailureInput,
    SourceFinalizationInput,
    SourceIngestionInput,
    SourceIngestionResult,
)
from harborrag_runtime.temporal.source_batch_workflow import SourceBatchWorkflow
from harborrag_runtime.temporal.source_workflow import SourceIngestionWorkflow
from harborrag_runtime.testing.release_doubles import processing_profile
from runtime_ingestion.discovery_support import (
    OTHER_TENANT,
    SOURCE_KEY,
    TENANT,
    RecordingRun,
    stored_mapping,
)

from ...fixtures.connectors import DescriptorConnector
from ...fixtures.release import build_control_plane, build_release_resources, build_release_service

pytestmark = [pytest.mark.graybox, pytest.mark.acl]

ONE_DOCUMENT_PER_BATCH = 1
"""Puts each planned document in a batch of its own, so the run starts one batch per document."""
WORKFLOWS = (SourceIngestionWorkflow, SourceBatchWorkflow, DocumentIngestionWorkflow)


def _source(labels: SourceLabels, *, task_id: str) -> SourceIngestionInput:
    """Return the ``local-docs`` run submitted with ``labels``, one document per batch."""
    processing = processing_profile()
    return SourceIngestionInput(
        task_id=task_id,
        tenant_id=TENANT,
        connector_name=SOURCE_KEY,
        connector_type="local",
        connection_id=SOURCE_KEY,
        source_scope_id="docs",
        configuration_fingerprint="local-config-v1",
        processing=ProcessingProfileInput(
            parser_profile=processing.parser_profile,
            normalizer_version=processing.normalizer_version,
            chunk_strategy=processing.chunk_strategy,
            dense_encoder_profile=processing.dense_encoder_profile,
            sparse_encoder_profile=processing.sparse_encoder_profile,
            graph_projection_version=processing.graph_projection_version,
        ),
        batch_size=ONE_DOCUMENT_PER_BATCH,
        labels=labels,
    )


def _plans(store: MemoryObjectStore) -> SourcePlanRepository:
    """Return the source plan store over ``store``."""
    return SourcePlanRepository(ImmutableArtifactWriter(store), ImmutableArtifactReader(store))


@dataclass(frozen=True)
class _Published:
    """One document the publish stub published.

    Attributes:
        document_index: The index the document workflow carried.
        planned: The plan entry that index resolved to.
    """

    document_index: int
    planned: PlannedDocumentRelease


class _StubActivities:
    """Every activity a source run reaches after discovery, as stubs.

    Capture and parse pass the document through, with no canonical artifact, so the
    document workflow goes straight to publishing.

    Args:
        plans: The plan store discovery writes to.

    Attributes:
        published: Each published document, in publish order.
        finalized: The finalization request of each run that reached it.
        failures: The error type of each recorded document or source failure.
    """

    published: list[_Published]
    finalized: list[SourceFinalizationInput]
    failures: list[str]

    def __init__(self, plans: SourcePlanRepository) -> None:
        self._documents = PlanDocumentResolver(plans)
        self.published = []
        self.finalized = []
        self.failures = []

    @activity.defn(name="harborrag.fetch_and_capture_raw")
    async def capture(self, request: DocumentIngestionInput) -> RawCaptureResult:
        """Capture nothing, naming the document by its index."""
        return RawCaptureResult(
            document=request,
            document_id=f"document-{request.document_index}",
            document_version_id=f"version-{request.document_index}",
            decision="changed",
        )

    @activity.defn(name="harborrag.parse_and_normalize")
    async def parse(self, request: RawCaptureResult) -> PreparedDocument:
        """Prepare the document with no canonical artifact, so no release stage runs."""
        return PreparedDocument(
            document=request.document,
            document_id=request.document_id,
            document_version_id=f"version-{request.document.document_index}",
            decision=request.decision,
        )

    @activity.defn(name="harborrag.publish_version")
    async def publish(self, request: PreparedDocument) -> DocumentIngestionOutcome:
        """Resolve the document's plan entry, as the real activity does, and keep it."""
        planned = await self._documents.get(request.document)
        self.published.append(_Published(request.document.document_index, planned))
        return DocumentIngestionOutcome.PUBLISHED

    @activity.defn(name="harborrag.record_document_failure")
    async def record_document_failure(self, request: DocumentFailureInput) -> None:
        """Keep the document failure's error type."""
        self.failures.append(request.error_type)

    @activity.defn(name="harborrag.record_source_failure")
    async def record_source_failure(self, request: SourceFailureInput) -> None:
        """Keep the source failure's error code."""
        self.failures.append(request.error_code)

    @activity.defn(name="harborrag.finalize_source_ingestion")
    async def finalize(self, request: SourceFinalizationInput) -> SourceIngestionResult:
        """Keep the request and report the run's counts as completed."""
        self.finalized.append(request)
        return SourceIngestionResult(
            task_id=request.source.task_id,
            scan_id=request.scan_id,
            discovered=request.summary.total,
            published=request.summary.published,
            unchanged=request.summary.unchanged,
            failed=request.summary.failed,
            removal_candidates=(),
            unresolved_relations=0,
        )

    @activity.defn(name="harborrag.cleanup_source_projections")
    async def cleanup(self, request: object) -> ProjectionCleanupResult:
        """Report that no projection was claimed."""
        del request
        return ProjectionCleanupResult(claimed=0, completed=0, cancelled=0, failed=0)

    def all(self) -> list[Callable[..., Any]]:
        """Return the stubs to register on a worker."""
        return [
            self.capture,
            self.parse,
            self.publish,
            self.record_document_failure,
            self.record_source_failure,
            self.finalize,
            self.cleanup,
        ]


async def _run_source(
    environment: WorkflowEnvironment,
    source: SourceIngestionInput,
    activities: Sequence[Callable[..., Any]],
) -> tuple[WorkflowHandle[Any, Any], SourceIngestionResult | WorkflowFailureError]:
    """Run ``source`` on one worker per task queue; return its handle and result or failure."""
    queues = source.workflow_options.task_queues
    async with AsyncExitStack() as stack:
        for queue in set(queues.as_tuple()):
            worker = Worker(
                environment.client,
                task_queue=queue,
                workflows=list(WORKFLOWS),
                activities=list(activities),
                workflow_runner=UnsandboxedWorkflowRunner(),
            )
            await stack.enter_async_context(worker)
        handle = await environment.client.start_workflow(
            SourceIngestionWorkflow.run,
            source,
            id=f"harborrag-source:{source.task_id}",
            task_queue=queues.discovery,
        )
        try:
            result: SourceIngestionResult | WorkflowFailureError = await handle.result()
        except WorkflowFailureError as error:
            result = error
    return handle, result


def _children_started(history: WorkflowHistory) -> list[str]:
    """Return the workflow type of every child the run started, in order."""
    initiated = EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
    return [
        event.start_child_workflow_execution_initiated_event_attributes.workflow_type.name
        for event in history.events
        if event.event_type == initiated
    ]


def _discovery_attempts(history: WorkflowHistory) -> list[int]:
    """Read discovery attempt numbers since Temporal can omit earlier retries from history."""
    discovery_ids = {
        event.event_id
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "harborrag.discover_source_items"
    }
    return [
        event.activity_task_started_event_attributes.attempt
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
        and event.activity_task_started_event_attributes.scheduled_event_id in discovery_ids
    ]


async def _plan_entries(
    plans: SourcePlanRepository, finalized: SourceFinalizationInput
) -> list[PlannedDocumentRelease]:
    """Return every entry of the plan the finalized run published from, in plan order."""
    planned = await plans.documents(
        to_artifact_reference(finalized.plan_reference),
        context=StorageOperationContext.system(TENANT),
    )
    return [item async for page in planned.pages() for item in page]


async def _descriptor_connector(**kwargs: object) -> DescriptorConnector:
    """Return a connector that discovers one document with one attachment."""
    del kwargs
    return DescriptorConnector()


@pytest.mark.asyncio
async def test_labels_reach_publish_through_source_batch_and_document_workflows(
    environment: WorkflowEnvironment, tmp_path: Path
) -> None:
    """Each planned document is published once, from its own plan entry, with the run's labels.

    Mutants killed: a batch that passes ``document_index=index + 1``, which publishes the
    wrong entry and fails the last; and a source workflow that starts every batch at index
    0, which publishes the first document twice. The batch and source workflow tests catch
    both by the indexes they pass on; this one shows what gets published.
    """
    mapping = await stored_mapping()
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    plans = _plans(resources.store)
    stubs = _StubActivities(plans)
    async with control, resources.store:
        runtime = SimpleNamespace(
            source_labels=mapping.resolver,
            sources=SourceIngestionService(
                control=control, documents=build_release_service(resources)
            ),
            source_plans=plans,
            connector=_descriptor_connector,
            connection_health=ConnectionHealth(None),
        )
        discovery = IngestionActivities(cast(Any, runtime)).discover_source_items
        handle, result = await _run_source(
            environment,
            _source(mapping.submitted, task_id="task-labels-workflows"),
            [discovery, *stubs.all()],
        )
        assert isinstance(result, SourceIngestionResult)
        [finalized] = stubs.finalized
        entries = await _plan_entries(plans, finalized)
        children = _children_started(await handle.fetch_history())

    published = sorted(stubs.published, key=lambda item: item.document_index)
    assert len(entries) == 2
    assert children == ["harborrag.source_batch"] * len(entries)
    assert [item.document_index for item in published] == list(range(len(entries)))
    assert [item.planned for item in published] == entries
    assert {item.planned.request.labels for item in published} == {mapping.submitted}
    assert (result.published, result.failed, stubs.failures) == (len(entries), 0, [])


@pytest.mark.asyncio
async def test_invalid_mapping_fails_the_run_before_any_batch_or_publish(
    environment: WorkflowEnvironment,
) -> None:
    """A connection whose project moved to another tenant fails the run with no batch.

    Mutants killed: the mapping refusal retried or caught, so the run plans and starts a
    batch; a refusal that reaches the connector or the plan store first.
    """
    mapping = await stored_mapping()
    mapping.move_project_to(OTHER_TENANT)
    run = RecordingRun(mapping.resolver, observed=True)
    store = MemoryObjectStore()
    stubs = _StubActivities(_plans(store))

    handle, result = await _run_source(
        environment,
        _source(mapping.submitted, task_id="task-labels-moved"),
        [run.activities.discover_source_items, *stubs.all()],
    )
    history = await handle.fetch_history()

    assert isinstance(result, WorkflowFailureError)
    assert terminal_failure_code(result) == "source_mapping_invalid"
    assert _discovery_attempts(history) == [1]
    assert _children_started(history) == []
    assert stubs.published == []
    assert stubs.finalized == []
    run.assert_untouched()


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    """Start a time-skipping Temporal test server, or skip when it cannot start.

    The module is ``acl``, so under strict mode the skip fails the test.
    """
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except (OSError, RuntimeError) as error:
        pytest.skip(f"Temporal test server unavailable: {error}")
    try:
        yield env
    finally:
        await env.shutdown()
