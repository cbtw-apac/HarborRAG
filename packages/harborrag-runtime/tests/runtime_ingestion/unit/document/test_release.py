"""End-to-end document release pipeline behavior."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import func, select

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_VERSIONS,
    DOCUMENTS,
)
from harborrag_adapters.repositories.object_store import MemoryObjectStore
from harborrag_core.contracts.errors import (
    LabelGap,
    MappingGap,
    SourceLabelsInvalidError,
    SourceMappingError,
)
from harborrag_core.domain.document import Document
from harborrag_core.ingestion import (
    ChangeFingerprintBuilder,
    DocumentVersionCandidate,
    GraphOwnershipScope,
    KnowledgeNodeKind,
    ReindexJobState,
    SourceAdmissionDecision,
)
from harborrag_core.ingestion.labels import LABEL_TENANT_KEY
from harborrag_core.schemas.object_store import ObjectReference, PutObjectRequest
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion.maintenance.reindex import DocumentReindexService, ReindexRequest
from harborrag_engine.ingestion.release.dependencies import DocumentReleaseDependencies
from harborrag_engine.ingestion.release.models import (
    DocumentReleaseOutcome,
    DocumentReleaseRequest,
)
from harborrag_engine.ingestion.release.pipeline import DocumentStagePipeline
from harborrag_engine.ingestion.release.preparation import DocumentPreparationStages
from harborrag_engine.ingestion.release.projection_coordinator import DocumentProjectionCoordinator
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.ingestion.release.stage_models import PreparedDocumentStage
from harborrag_runtime.testing.deterministic_embedder import DeterministicEmbedClient

from ...fixtures.connectors import (
    SourceConnector,
    TextParser,
)
from ...fixtures.release import (
    RELEASE_LABELS,
    ReleaseResources,
    build_control_plane,
    build_dependencies,
    build_release_resources,
    build_release_service,
    clear_document_labels,
    processing_profile,
    release_request,
)
from ...fixtures.storage import (
    InMemoryKnowledgeGraph,
    InMemoryVectorRepository,
)

EARLIER = "https://example.sharepoint.com/sites/eng/_layouts/15/Doc.aspx"

pytestmark = pytest.mark.unit


class RecordingPreparation(DocumentPreparationStages):
    """The real preparation stages, recording each candidate a reindex registers.

    Args:
        dependencies: Ports and stores the stages read and write.
    """

    def __init__(self, dependencies: DocumentReleaseDependencies) -> None:
        super().__init__(dependencies)
        self.candidates: list[DocumentVersionCandidate] = []

    async def prepare_canonical(
        self,
        *,
        tenant_id: str,
        candidate: DocumentVersionCandidate,
        document: Document,
        decision: SourceAdmissionDecision,
    ) -> PreparedDocumentStage:
        """Record ``candidate``, then register it as the real stages do."""
        self.candidates.append(candidate)
        return await super().prepare_canonical(
            tenant_id=tenant_id, candidate=candidate, document=document, decision=decision
        )


class RecordingPipeline(DocumentStagePipeline):
    """The real stage pipeline, recording each candidate and request a reindex releases.

    Args:
        dependencies: Ports and stores the stages read and write.
    """

    def __init__(self, dependencies: DocumentReleaseDependencies) -> None:
        super().__init__(dependencies)
        self.recorded_preparation = RecordingPreparation(dependencies)
        self.preparation = self.recorded_preparation
        self.requests: list[DocumentReleaseRequest] = []

    async def release_prepared(
        self, request: DocumentReleaseRequest, prepared: PreparedDocumentStage
    ) -> DocumentReleaseOutcome:
        """Record ``request``, then release it as the real pipeline does."""
        self.requests.append(request)
        return await super().release_prepared(request, prepared)


async def _version_count(control: IngestionControlPlaneDatabase, document_id: str) -> int:
    """Return how many versions of ``document_id`` the control plane holds."""
    async with control._client.sessions() as session:
        result = await session.execute(
            select(func.count())
            .select_from(DOCUMENT_VERSIONS)
            .where(DOCUMENT_VERSIONS.c.document_id == document_id)
        )
        return int(result.scalar_one())


async def _document_count(control: IngestionControlPlaneDatabase) -> int:
    """Return how many ``documents`` rows the control plane holds."""
    async with control._client.sessions() as session:
        result = await session.execute(select(func.count()).select_from(DOCUMENTS))
        return int(result.scalar_one())


def _reindex_to(graph_projection_version: str, document_id: str) -> ReindexRequest:
    """Return a reindex of one ``default`` document to another graph projection version."""
    return ReindexRequest(
        reindex_job_id=f"reindex-{graph_projection_version}",
        tenant_id="default",
        processing=processing_profile().model_copy(
            update={"graph_projection_version": graph_projection_version}
        ),
        document_id=document_id,
    )


@pytest.mark.asyncio
async def test_release_publishes_and_unchanged_replay_skips_expensive_stages(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Release publishes, and an unchanged replay skips the expensive stages.

    Both loggers are captured at DEBUG with the same handler, so neither must raise the
    other's level. Each parsed document reports how long every parse step took.
    """
    control = build_control_plane(tmp_path)
    store = MemoryObjectStore()
    connector = SourceConnector()
    parser = TextParser()
    embed = DeterministicEmbedClient()
    vectors = InMemoryVectorRepository()
    graph = InMemoryKnowledgeGraph()
    async with control, store:
        service = build_release_service(
            ReleaseResources(control, store, parser, embed, vectors, graph)
        )
        await service.provision(tenant_id="default")

        with (
            caplog.at_level(
                logging.DEBUG,
                logger="harborrag.engine.ingestion.release.pipeline",
            ),
            caplog.at_level(logging.DEBUG, logger="harborrag.engine.ingestion.release.capture"),
        ):
            first = await service.release(
                release_request(source_version="1"),
                connector,
            )
        expensive_counts = (connector.loads, parser.calls, len(embed.inputs))
        replay = await service.release(
            release_request(source_version="1"),
            connector,
        )

        assert first.published is True
        assert first.evidence_chunks >= 1
        assert first.document_version_id is not None
        manifest = await control.reliability.projection_manifest(first.document_version_id)
        assert manifest is not None
        assert manifest.comment_artifact is not None
        assert manifest.comment_artifact.key == (
            f"comments/{first.document_id}/{first.document_version_id}.json"
        )
        assert manifest.canonical_comment_ids == ()
        assert manifest.canonical_table_ids == ()
        assert manifest.table_artifacts == ()
        assert replay.decision == SourceAdmissionDecision.UNCHANGED
        assert (connector.loads, parser.calls, len(embed.inputs)) == expensive_counts
        assert "Document stage completed" in caplog.text
        assert "Document parsed" in caplog.text
        assert "parse_ms=" in caplog.text and "persist_ms=" in caplog.text
        assert "stage=WriteVectorProjection" in caplog.text
        assert "Document pipeline completed" in caplog.text


@pytest.mark.asyncio
async def test_contentless_document_is_skipped_as_unsupported(tmp_path: Path) -> None:
    """A document with no body and no title is skipped as unsupported.

    A body-less page whose title is a real page name is published with that title as its
    content; the document that has genuinely nothing is the one whose title is only the
    normalizer's fallback to the record id.
    """
    control = build_control_plane(tmp_path)
    store = MemoryObjectStore()
    connector = SourceConnector()
    connector.body = ""
    connector.title = None
    parser = TextParser()
    embed = DeterministicEmbedClient()
    vectors = InMemoryVectorRepository()
    graph = InMemoryKnowledgeGraph()
    async with control, store:
        service = build_release_service(
            ReleaseResources(control, store, parser, embed, vectors, graph)
        )

        outcome = await service.release(release_request(source_version="empty-1"), connector)

        assert outcome.decision == SourceAdmissionDecision.UNSUPPORTED
        assert outcome.published is False
        assert outcome.evidence_chunks == 0
        assert embed.inputs == []


@pytest.mark.asyncio
async def test_reindex_rebuilds_from_canonical_without_connector_or_parser_calls(
    tmp_path: Path,
) -> None:
    """Reindex republishes from the canonical artifact and replays as a no-op."""
    control = build_control_plane(tmp_path)
    resources = ReleaseResources(
        control=control,
        store=MemoryObjectStore(),
        parser=TextParser(),
        embed=DeterministicEmbedClient(),
        vectors=InMemoryVectorRepository(),
        graph=InMemoryKnowledgeGraph(),
    )
    connector = SourceConnector()
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        documents = DocumentReleaseService(dependencies)
        first = await documents.release(release_request(source_version="1"), connector)
        connector_calls = connector.loads
        parser_calls = resources.parser.calls
        embedding_calls = len(resources.embed.inputs)
        target = processing_profile().model_copy(update={"graph_projection_version": "graph-v2"})

        job = await DocumentReindexService(dependencies).run(
            ReindexRequest(
                reindex_job_id="reindex-1",
                tenant_id="default",
                processing=target,
                document_id=first.document_id,
            )
        )

        active = await control.document_versions.active_snapshot(first.document_id)
        previous = await control.document_versions.get_version(str(first.document_version_id))
        assert job.status == ReindexJobState.COMPLETED
        assert job.connector_call_count == 0
        assert job.scanned_count == 1
        assert job.published_count == 1
        assert connector.loads == connector_calls
        assert resources.parser.calls == parser_calls
        assert len(resources.embed.inputs) == embedding_calls
        assert active is not None
        assert previous is not None
        assert str(active.document_version_id) != first.document_version_id
        assert (
            active.fingerprints.canonical_content_hash
            == previous.fingerprints.canonical_content_hash
        )
        assert (
            active.fingerprints.processing_fingerprint
            == ChangeFingerprintBuilder().processing_fingerprint(profile=target)
        )

        calls_after_reindex = len(resources.embed.inputs)
        replay = await DocumentReindexService(dependencies).run(
            ReindexRequest(
                reindex_job_id="reindex-1",
                tenant_id="default",
                processing=target,
                document_id=first.document_id,
            )
        )
        assert replay == job
        assert len(resources.embed.inputs) == calls_after_reindex
        assert connector.loads == connector_calls


@pytest.mark.asyncio
async def test_failed_reindex_keeps_active_version_and_replays_canonical_boundary(
    tmp_path: Path,
) -> None:
    """A reindex that fails keeps the active version, and its rerun publishes."""
    control = build_control_plane(tmp_path)
    resources = ReleaseResources(
        control=control,
        store=MemoryObjectStore(),
        parser=TextParser(),
        embed=DeterministicEmbedClient(),
        vectors=InMemoryVectorRepository(),
        graph=InMemoryKnowledgeGraph(),
    )
    connector = SourceConnector()
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        first = await DocumentReleaseService(dependencies).release(
            release_request(source_version="1"),
            connector,
        )
        connector_calls = connector.loads
        target = processing_profile().model_copy(update={"graph_projection_version": "graph-v3"})
        request = ReindexRequest(
            reindex_job_id="reindex-retry",
            tenant_id="default",
            processing=target,
            document_id=first.document_id,
        )
        reindex = DocumentReindexService(dependencies)
        resources.graph.fail_writes = True

        failed = await reindex.run(request)

        active = await control.document_versions.active_snapshot(first.document_id)
        assert failed.status == ReindexJobState.FAILED
        assert failed.failure_count == 1
        assert active is not None
        assert str(active.document_version_id) == first.document_version_id
        assert connector.loads == connector_calls

        resources.graph.fail_writes = False
        recovered = await reindex.run(request)
        active = await control.document_versions.active_snapshot(first.document_id)
        assert recovered.status == ReindexJobState.COMPLETED
        assert recovered.published_count == 1
        assert active is not None
        assert str(active.document_version_id) != first.document_version_id
        assert connector.loads == connector_calls


@pytest.mark.asyncio
async def test_metadata_refresh_reencodes_only_route_and_graph_failure_keeps_old_active(
    tmp_path: Path,
) -> None:
    """A metadata change re-encodes the route only, and a graph failure keeps the old active."""
    control = build_control_plane(tmp_path)
    store = MemoryObjectStore()
    connector = SourceConnector()
    parser = TextParser()
    embed = DeterministicEmbedClient()
    vectors = InMemoryVectorRepository()
    graph = InMemoryKnowledgeGraph()
    async with control, store:
        service = build_release_service(
            ReleaseResources(control, store, parser, embed, vectors, graph)
        )
        await service.provision(tenant_id="default")
        first = await service.release(release_request(source_version="1"), connector)
        initial_embeddings = len(embed.inputs)

        connector.labels = ["production"]
        metadata = await service.release(
            release_request(
                source_version="1",
                discovery_decision=SourceAdmissionDecision.METADATA_CHANGED,
            ),
            connector,
        )
        assert metadata.decision == SourceAdmissionDecision.METADATA_CHANGED
        assert len(embed.inputs) == initial_embeddings + 1

        connector.body = "A changed worker timeout."
        graph.fail_writes = True
        with pytest.raises(ConnectionError, match="graph unavailable"):
            await service.release(release_request(source_version="2"), connector)

        active = await control.document_versions.active_snapshot(first.document_id)
        cleanup = await control.reliability.pending_cleanup_jobs(tenant_id="default")
        assert active is not None
        assert str(active.document_version_id) == metadata.document_version_id
        assert any(str(job.document_version_id) != metadata.document_version_id for job in cleanup)


@pytest.mark.asyncio
async def test_failed_release_replays_from_canonical_without_connector_or_parser(
    tmp_path: Path,
) -> None:
    """A failed version replays from its canonical artifact and becomes active."""
    control = build_control_plane(tmp_path)
    resources = ReleaseResources(
        control=control,
        store=MemoryObjectStore(),
        parser=TextParser(),
        embed=DeterministicEmbedClient(),
        vectors=InMemoryVectorRepository(),
        graph=InMemoryKnowledgeGraph(),
    )
    connector = SourceConnector()
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        service = DocumentReleaseService(dependencies)
        first = await service.release(release_request(source_version="1"), connector)
        connector.body = "Replay this changed body from its canonical artifact."
        resources.graph.fail_writes = True

        with pytest.raises(ConnectionError, match="graph unavailable"):
            await service.release(release_request(source_version="2"), connector)

        failed_jobs = await control.reliability.pending_cleanup_jobs(tenant_id="default")
        failed_version_id = next(
            str(job.document_version_id)
            for job in failed_jobs
            if str(job.document_version_id) != first.document_version_id
        )
        connector_calls = connector.loads
        parser_calls = resources.parser.calls
        resources.graph.fail_writes = False

        replayed = await service.replay(
            release_request(source_version="2"),
            failed_version_id,
        )

        active = await control.document_versions.active_snapshot(first.document_id)
        assert replayed.published is True
        assert replayed.document_version_id == failed_version_id
        assert active is not None
        assert str(active.document_version_id) == failed_version_id
        assert connector.loads == connector_calls
        assert resources.parser.calls == parser_calls


class _PutCountingStore(MemoryObjectStore):
    def __init__(self) -> None:
        super().__init__()
        self.put_keys: list[str] = []

    async def put(
        self, request: PutObjectRequest, *, context: StorageOperationContext
    ) -> ObjectReference:
        self.put_keys.append(request.key)
        return await super().put(request, context=context)


@pytest.mark.asyncio
async def test_release_writes_each_artifact_once_and_no_relation_artifact(
    tmp_path: Path,
) -> None:
    """A release writes every artifact once and no relation artifact."""
    control = build_control_plane(tmp_path)
    store = _PutCountingStore()
    vectors = InMemoryVectorRepository()
    graph = InMemoryKnowledgeGraph()
    async with control, store:
        service = build_release_service(
            ReleaseResources(
                control,
                store,
                TextParser(),
                DeterministicEmbedClient(),
                vectors,
                graph,
            )
        )
        await service.provision(tenant_id="default")

        outcome = await service.release(
            release_request(source_version="1"),
            SourceConnector(),
        )

        assert outcome.published is True
        assert outcome.document_version_id is not None
        repeated = sorted({key for key in store.put_keys if store.put_keys.count(key) > 1})
        assert repeated == []
        assert not any(key.startswith("relations/") for key in store.put_keys)
        snapshot = await control.document_versions.get_version(outcome.document_version_id)
        assert snapshot is not None
        assert snapshot.relation_artifact is None
        assert snapshot.canonical_artifact is not None


@pytest.mark.asyncio
async def test_retried_publish_of_an_already_active_version_is_a_replay(
    tmp_path: Path,
) -> None:
    """A retried publish of an already active version is a replay.

    The publish commits, the attempt times out, and Temporal runs it again; that used to
    raise "document version in ACTIVE cannot publish".
    """
    control = build_control_plane(tmp_path)
    store = MemoryObjectStore()
    async with control, store:
        resources = ReleaseResources(
            control,
            store,
            TextParser(),
            DeterministicEmbedClient(),
            InMemoryVectorRepository(),
            InMemoryKnowledgeGraph(),
        )
        service = build_release_service(resources)
        await service.provision(tenant_id="default")
        first = await service.release(release_request(source_version="1"), SourceConnector())
        assert first.published is True
        assert first.document_version_id is not None
        snapshot = await control.document_versions.get_version(first.document_version_id)
        assert snapshot is not None

        retried = await DocumentStagePipeline(
            build_dependencies(resources)
        ).projections.publish_version(
            release_request(source_version="1"),
            PreparedDocumentStage(
                document_id=str(snapshot.document_id),
                document_version_id=first.document_version_id,
                decision=SourceAdmissionDecision.NEW,
                canonical_reference=snapshot.canonical_artifact,
            ),
        )

        assert retried.publication is not None
        assert retried.publication.replayed is True
        active = await control.document_versions.active_snapshot(str(snapshot.document_id))
        assert active is not None
        assert str(active.document_version_id) == first.document_version_id


@pytest.mark.asyncio
async def test_release_adopts_an_unrecorded_canonical_left_by_an_earlier_attempt(
    tmp_path: Path,
) -> None:
    """Release adopts a canonical object an earlier attempt wrote but did not record.

    An attempt wrote the canonical object, then timed out before recording it; the retry
    re-parses to different bytes (OCR under load). That used to fail permanently with
    "immutable artifact key already contains different content". The deterministic ids are
    learned from a clean run first.
    """
    from harborrag_adapters.repositories.object_store import (
        CanonicalDocumentArtifactRepository,
        ImmutableArtifactReader,
        ImmutableArtifactWriter,
    )

    probe_control = build_control_plane(tmp_path / "probe")
    probe_store = MemoryObjectStore()
    async with probe_control, probe_store:
        probe = build_release_service(
            ReleaseResources(
                probe_control,
                probe_store,
                TextParser(),
                DeterministicEmbedClient(),
                InMemoryVectorRepository(),
                InMemoryKnowledgeGraph(),
            )
        )
        await probe.provision(tenant_id="default")
        baseline = await probe.release(release_request(source_version="1"), SourceConnector())
        assert baseline.document_version_id is not None
        snapshot = await probe_control.document_versions.get_version(baseline.document_version_id)
        assert snapshot is not None and snapshot.canonical_artifact is not None
        canonical = await CanonicalDocumentArtifactRepository(
            ImmutableArtifactWriter(probe_store), ImmutableArtifactReader(probe_store)
        ).get(snapshot.canonical_artifact, context=StorageOperationContext.system("default"))

    control = build_control_plane(tmp_path / "retry")
    store = MemoryObjectStore()
    async with control, store:
        earlier = canonical
        earlier.provenance.extra["parser_note"] = "written by an earlier attempt"
        await CanonicalDocumentArtifactRepository(
            ImmutableArtifactWriter(store), ImmutableArtifactReader(store)
        ).put(
            document_id=str(snapshot.document_id),
            document_version_id=baseline.document_version_id,
            document=earlier,
            context=StorageOperationContext.system("default"),
        )
        service = build_release_service(
            ReleaseResources(
                control,
                store,
                TextParser(),
                DeterministicEmbedClient(),
                InMemoryVectorRepository(),
                InMemoryKnowledgeGraph(),
            )
        )
        await service.provision(tenant_id="default")

        outcome = await service.release(release_request(source_version="1"), SourceConnector())

        assert outcome.published is True
        assert outcome.document_version_id == baseline.document_version_id
        recorded = await control.document_versions.get_version(baseline.document_version_id)
        assert recorded is not None and recorded.canonical_artifact is not None
        assert recorded.canonical_artifact.sha256 != snapshot.canonical_artifact.sha256


@pytest.mark.acl
@pytest.mark.asyncio
async def test_release_writes_the_request_labels_on_the_document(tmp_path: Path) -> None:
    """The release registers its document with the labels its request carries.

    Mutant killed: the request's labels left off the candidate that capture registers,
    so the ``documents`` row stays unlabelled.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        outcome = await build_release_service(resources).release(
            release_request(source_version="1"), SourceConnector()
        )
        stored = await control.document_versions.document_labels([outcome.document_id])

    assert outcome.published is True
    assert stored == {outcome.document_id: RELEASE_LABELS}


@pytest.mark.acl
@pytest.mark.asyncio
async def test_release_writes_graph_records_with_the_run_labels(tmp_path: Path) -> None:
    """Every graph record the release writes carries the run's labels, by rule GL.

    The tenant node holds the tenant label only; every other record belongs to the
    document's own scope and holds all three.

    Mutant killed: ``write_graph_projection`` passing labels other than the run's, so the
    graph records name another project or source.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        outcome = await build_release_service(resources).release(
            release_request(source_version="1"), SourceConnector()
        )

    graph = resources.graph
    records = {**graph.nodes, **graph.relations}
    expected = {
        key: (
            {LABEL_TENANT_KEY: RELEASE_LABELS.tenant_id}
            if record.ownership_scope is GraphOwnershipScope.TENANT
            else RELEASE_LABELS.payload()
        )
        for key, record in records.items()
    }
    assert outcome.published is True
    assert graph.nodes and graph.relations
    assert graph.labels_by_key == expected


@pytest.mark.acl
@pytest.mark.asyncio
async def test_unlabelled_request_fails_before_fetch_and_registers_nothing(tmp_path: Path) -> None:
    """A request planned before labels existed is refused before the source is fetched.

    It is the document stage of a run left in flight by the deploy: nothing is fetched,
    captured or registered for it.

    Mutant killed: ``require_labels`` placed after the fetch, so the connector loads the item.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    connector = SourceConnector()
    async with control, resources.store:
        with pytest.raises(SourceLabelsInvalidError) as raised:
            await build_release_service(resources).release(
                release_request(source_version="1", labels=None), connector
            )
        documents = await _document_count(control)

    assert raised.value.gap is LabelGap.RUN_UNLABELLED
    assert connector.loads == 0
    assert documents == 0


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reindex_reads_labels_from_postgres(tmp_path: Path) -> None:
    """Reindex releases a document with the labels its registration stored.

    It has no connector and no run to take them from. Labels on the points are asserted
    once the point writer carries them.

    Mutants killed: the stored labels read but left off the reindex's release request, or
    off the candidate it registers.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        first = await DocumentReleaseService(dependencies).release(
            release_request(source_version="1"), SourceConnector()
        )
        pipeline = RecordingPipeline(dependencies)

        job = await DocumentReindexService(dependencies, pipeline=pipeline).run(
            _reindex_to("graph-v2", first.document_id)
        )
        stored = await control.document_versions.document_labels([first.document_id])

    assert job.status == ReindexJobState.COMPLETED
    assert job.published_count == 1
    assert [request.labels for request in pipeline.requests] == [RELEASE_LABELS]
    candidates = pipeline.recorded_preparation.candidates
    assert [candidate.labels for candidate in candidates] == [RELEASE_LABELS]
    assert stored == {first.document_id: RELEASE_LABELS}


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reindex_of_an_unlabelled_document_fails_and_keeps_the_active_version(
    tmp_path: Path,
) -> None:
    """A document with no stored labels is counted as failed and keeps its active version.

    Its labels are cleared after the release, as on a row written before labels existed.

    Mutants killed: the label check removed, so the document is republished unlabelled;
    the check moved after the candidate is registered, so a new version row is left;
    the job recording a class-derived code instead of the error's own ``error_code``.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        first = await DocumentReleaseService(dependencies).release(
            release_request(source_version="1"), SourceConnector()
        )
        await clear_document_labels(control)
        versions = await _version_count(control, first.document_id)

        job = await DocumentReindexService(dependencies).run(
            _reindex_to("graph-v4", first.document_id)
        )
        active = await control.document_versions.active_snapshot(first.document_id)
        versions_after = await _version_count(control, first.document_id)

    assert job.status == ReindexJobState.FAILED
    assert job.failure_count == 1
    assert job.last_error_code == "source_labels_invalid"
    assert active is not None
    assert str(active.document_version_id) == first.document_version_id
    assert versions_after == versions


class _MappingRefusingPipeline(RecordingPipeline):
    """A pipeline whose release finds that the document's source has no record."""

    async def release_prepared(
        self, request: DocumentReleaseRequest, prepared: PreparedDocumentStage
    ) -> DocumentReleaseOutcome:
        """Refuse the release as the control plane does for a source with no record."""
        raise SourceMappingError(MappingGap.SOURCE_MISSING)


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reindex_of_an_unmapped_source_records_the_mapping_error_code(
    tmp_path: Path,
) -> None:
    """A source-mapping refusal fails the job with ``source_mapping_invalid``.

    Mutant killed: ``SourceMappingError`` dropped from the reindex's own-code branch, so
    the job records ``reindex-sourcemappingerror`` and an operator searching for
    ``source_mapping_invalid`` misses it.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        first = await DocumentReleaseService(dependencies).release(
            release_request(source_version="1"), SourceConnector()
        )

        job = await DocumentReindexService(
            dependencies, pipeline=_MappingRefusingPipeline(dependencies)
        ).run(_reindex_to("graph-v5", first.document_id))

    assert job.status == ReindexJobState.FAILED
    assert job.last_error_code == "source_mapping_invalid"


@pytest.mark.asyncio
async def test_a_retry_keeps_the_graph_an_earlier_build_stored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document that failed after its graph was stored can be released by a newer build.

    The newer build writes another source link into the same graph. The version ID does
    not change with it, so every retry failed with "immutable artifact key already
    contains different content".
    """
    build_graph = DocumentProjectionCoordinator.build_graph

    def with_earlier_link(self, **inputs):
        batch = build_graph(self, **inputs)
        return replace(
            batch,
            nodes=tuple(
                node.model_copy(update={"attributes": {**node.attributes, "source_uri": EARLIER}})
                if node.node_kind == KnowledgeNodeKind.DOCUMENT_VERSION
                else node
                for node in batch.nodes
            ),
        )

    control = build_control_plane(tmp_path)
    graph = InMemoryKnowledgeGraph()
    store = MemoryObjectStore()
    async with control, store:
        service = build_release_service(
            ReleaseResources(
                control,
                store,
                TextParser(),
                DeterministicEmbedClient(),
                InMemoryVectorRepository(),
                graph,
            )
        )
        await service.provision(tenant_id="default")
        graph.fail_writes = True
        with monkeypatch.context() as earlier_build:
            earlier_build.setattr(DocumentProjectionCoordinator, "build_graph", with_earlier_link)
            with pytest.raises(ConnectionError, match="graph unavailable"):
                await service.release(release_request(source_version="1"), SourceConnector())
        graph.fail_writes = False

        outcome = await service.release(release_request(source_version="1"), SourceConnector())

    assert outcome.published is True
    links = [
        node.attributes.get("source_uri")
        for node in graph.nodes.values()
        if node.node_kind == KnowledgeNodeKind.DOCUMENT_VERSION
    ]
    assert links == [EARLIER]
