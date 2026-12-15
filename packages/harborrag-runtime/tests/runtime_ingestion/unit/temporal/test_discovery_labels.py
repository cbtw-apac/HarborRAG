"""Discovery checks a run's labels against its connection before it touches the source."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from temporalio.exceptions import ApplicationError

from harborrag_adapters.repositories.object_store import (
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
)
from harborrag_core.contracts.errors import (
    LabelGap,
    MappingGap,
    SourceLabelsInvalidError,
    SourceMappingError,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.source_query import ProcessingProfileInput
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeProjectRepository,
)
from harborrag_runtime.ingestion import SourceIngestionService, SourcePlanRepository
from harborrag_runtime.ingestion.connections import ConnectionHealth, SourceLabelResolver
from harborrag_runtime.temporal.conversion import to_artifact_reference
from harborrag_runtime.temporal.ingestion_activities import IngestionActivities
from harborrag_runtime.temporal.schemas import SourceIngestionInput
from runtime_ingestion.connection_support import (
    CountingLabelResolver,
    connection_row,
    project_row,
)

from ...fixtures.connectors import DescriptorConnector
from ...fixtures.release import (
    build_control_plane,
    build_release_resources,
    build_release_service,
    processing_profile,
)
from .test_ingestion_activities import RecordingObservability, RecordingOperations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "default"
OTHER_TENANT = "tenant-b"
SOURCE_KEY = "local-docs"
DEFAULT_PROJECT = "default"


@dataclass(frozen=True)
class StoredMapping:
    """The ``local-docs`` connection, its project, and the labels a run was submitted with.

    Attributes:
        resolver: The worker's label resolver over the stored rows.
        projects: The stored projects, which a test may move to another tenant.
        submitted: The labels the connection mapped to at submission.
    """

    resolver: CountingLabelResolver
    projects: FakeProjectRepository
    submitted: SourceLabels

    def move_project_to(self, tenant_id: str) -> None:
        """Store the connection's project under ``tenant_id`` after the run was submitted."""
        self.projects.projects[DEFAULT_PROJECT] = project_row(tenant_id=tenant_id)


async def _mapping() -> StoredMapping:
    """Store the connection and its project, and submit a run, counting no lookup yet."""
    connections = FakeConnectionRepository()
    await connections.put(
        connection_row(
            "local",
            tenant_id=TENANT,
            connection_id=SOURCE_KEY,
            config={"source_path": "/data/sources"},
        )
    )
    projects = FakeProjectRepository({DEFAULT_PROJECT: project_row(tenant_id=TENANT)})
    resolver = CountingLabelResolver(connections, projects)
    submitted = await resolver.resolve(tenant_id=TENANT, source_key=SOURCE_KEY)
    resolver.lookups = 0
    return StoredMapping(resolver, projects, submitted)


def _source(labels: SourceLabels | None, *, task_id: str = "task-labels") -> SourceIngestionInput:
    """Return the ``local-docs`` run, carrying ``labels`` from its submission."""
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
        labels=labels,
    )


class PlanProbe:
    """Source plan store that records a lookup and fails the run that made it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def find(self, **kwargs: object) -> None:
        """Record the lookup, then fail: a refused run must not reach its plan."""
        del kwargs
        self.calls.append("find")
        raise AssertionError("discovery looked up the source plan")


class RecordingRun:
    """Activities over a runtime that records every call discovery makes.

    Reaching the plan store or the connector fails the run with an ``AssertionError``.

    Args:
        labels: The label resolver the worker holds, or ``None`` for a worker without one.
        observed: Pass errors through unchanged when ``False``; translate them at the
            real Temporal boundary when ``True``.
    """

    def __init__(self, labels: SourceLabelResolver | None, *, observed: bool = False) -> None:
        self.connector_calls: list[dict[str, object]] = []
        self.plans = PlanProbe()
        self.sources = RecordingOperations()
        runtime = SimpleNamespace(
            source_labels=labels,
            source_plans=self.plans,
            sources=self.sources,
            connector=self._connector,
            connection_health=ConnectionHealth(None),
        )
        self.activities = IngestionActivities(cast(Any, runtime))
        if not observed:
            self.activities._observability = cast(Any, RecordingObservability())

    async def _connector(self, **kwargs: object) -> object:
        """Record that the run's connector was built, then fail the run."""
        self.connector_calls.append(kwargs)
        raise AssertionError("discovery built the run's connector")

    def assert_untouched(self) -> None:
        """Assert discovery built no connector, read no plan and recorded nothing."""
        assert self.connector_calls == []
        assert self.plans.calls == []
        assert self.sources.calls == []


@pytest.mark.asyncio
async def test_discovery_with_changed_mapping_fails_before_the_connector_is_built() -> None:
    """A connection mapped elsewhere since submission stops the run before any side effect.

    Mutants killed: the check placed after the connector is built or after the plan
    lookup; the check removed.
    """
    mapping = await _mapping()
    run = RecordingRun(mapping.resolver)

    with pytest.raises(SourceMappingError) as raised:
        await run.activities.discover_source_items(
            _source(replace(mapping.submitted, project_id="prj_before_the_move"))
        )

    assert raised.value.gap is MappingGap.CHANGED_SINCE_SUBMISSION
    assert mapping.resolver.lookups == 1
    run.assert_untouched()


@pytest.mark.asyncio
async def test_discovery_with_cross_tenant_mapping_fails_before_fetch() -> None:
    """A connection whose project moved to another tenant is refused before the fetch.

    Mutant killed: the resolver's ``SourceMappingError`` caught and the submitted
    labels used instead.
    """
    mapping = await _mapping()
    mapping.move_project_to(OTHER_TENANT)
    run = RecordingRun(mapping.resolver)

    with pytest.raises(SourceMappingError) as raised:
        await run.activities.discover_source_items(_source(mapping.submitted))

    assert raised.value.gap is MappingGap.PROJECT_IN_OTHER_TENANT
    run.assert_untouched()


@pytest.mark.asyncio
async def test_discovery_of_an_unlabelled_in_flight_run_fails_with_source_labels_invalid() -> None:
    """A run submitted before labels existed fails instead of being stamped.

    Mutant killed: the resolver stamps the run's labels instead of failing it. Default 8
    says an in-flight run fails, and ``retry-failures`` restamps its documents.
    """
    mapping = await _mapping()
    run = RecordingRun(mapping.resolver)

    with pytest.raises(SourceLabelsInvalidError) as raised:
        await run.activities.discover_source_items(_source(None))

    assert raised.value.gap is LabelGap.RUN_UNLABELLED
    assert mapping.resolver.lookups == 0
    run.assert_untouched()


@pytest.mark.asyncio
async def test_discovery_on_a_worker_without_a_connection_store_is_non_retryable() -> None:
    """A worker that cannot resolve labels fails the run, never discovers it unchecked.

    Mutant killed: the check skipped when the worker has no label resolver.
    """
    run = RecordingRun(None)

    with pytest.raises(ApplicationError, match="no connection store") as raised:
        await run.activities.discover_source_items(_source((await _mapping()).submitted))

    assert raised.value.non_retryable is True
    run.assert_untouched()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("labelled", "code"),
    [
        pytest.param(False, "source_labels_invalid", id="unlabelled"),
        pytest.param(True, "source_mapping_invalid", id="cross-tenant"),
    ],
)
async def test_discovery_refusals_reach_temporal_as_non_retryable_codes(
    *, labelled: bool, code: str
) -> None:
    """Through the real activity boundary each refusal keeps its code and is not retried.

    Mutant killed: either error classified as retryable, which retries a run that
    cannot succeed until an operator fixes the connection.
    """
    mapping = await _mapping()
    mapping.move_project_to(OTHER_TENANT)
    run = RecordingRun(mapping.resolver, observed=True)

    with pytest.raises(ApplicationError) as raised:
        await run.activities.discover_source_items(_source(mapping.submitted if labelled else None))

    assert raised.value.type == code
    assert raised.value.non_retryable is True
    run.assert_untouched()


@pytest.mark.asyncio
async def test_discovery_writes_the_run_labels_into_every_plan_entry(tmp_path: Path) -> None:
    """Every planned document carries the run's labels, attachments included.

    Mutant killed: ``SourceDescriptorMapper`` builds the release request without the
    run's labels.
    """
    mapping = await _mapping()
    labels = mapping.submitted
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    plans = SourcePlanRepository(
        ImmutableArtifactWriter(resources.store), ImmutableArtifactReader(resources.store)
    )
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
        source = _source(labels)
        result = await IngestionActivities(cast(Any, runtime)).discover_source_items(source)
        planned = await plans.documents(
            to_artifact_reference(result.plan_reference),
            context=StorageOperationContext.system(TENANT),
        )
        entries = [item async for page in planned.pages() for item in page]

    assert len(entries) == result.document_count == 2
    assert {item.request.labels for item in entries} == {labels}
    assert mapping.resolver.lookups == 1


async def _descriptor_connector(**kwargs: object) -> DescriptorConnector:
    """Return a connector that discovers one document with one attachment."""
    del kwargs
    return DescriptorConnector()
