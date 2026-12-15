"""Document release object-graph fixtures."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import update

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.backends.sqlite import prepare_sqlite_database
from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import DOCUMENTS
from harborrag_adapters.repositories.object_store import (
    CanonicalCommentArtifactRepository,
    CanonicalDocumentArtifactRepository,
    CanonicalTableArtifactRepository,
    ChunkArtifactReader,
    ChunkArtifactWriter,
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
    MemoryObjectStore,
    ProjectionArtifactRepository,
    RawDocumentArtifactRepository,
)
from harborrag_core.chunking import ConnectorType
from harborrag_core.chunking.tokenization import ApproximateTokenCounter
from harborrag_core.contracts.chunking import TokenCounter
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import (
    AdmissionSnapshot,
    ProcessingProfile,
    SourceAdmissionDecision,
    SourceIdentity,
    SparseEncoderProfile,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_engine.ingestion import (
    BM25SparseEncoder,
    ChunkingConfig,
    ChunkRepresentationEncoder,
    DocumentNormalizer,
    RepresentationEncodingPolicy,
    RepresentationReuseService,
    VectorProjectionPolicy,
    VectorProjectionStore,
    build_chunking_service,
)
from harborrag_engine.ingestion.release.dependencies import DocumentReleaseDependencies
from harborrag_engine.ingestion.release.models import DocumentReleaseRequest
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.ingestion.source.models import SourceIngestionRequest
from harborrag_runtime.ingestion import GraphRelationRepairService
from harborrag_runtime.ingestion.failure_classification import ingestion_failure_classifier
from harborrag_runtime.testing.deterministic_embedder import DeterministicEmbedClient

from .connectors import (
    TextParser,
)
from .storage import (
    InMemoryKnowledgeGraph,
    InMemoryVectorRepository,
)

RELEASE_LABELS = SourceLabels("default", "prj_test", "src_test")
"""Labels of the ``default`` tenant's documents the release fixtures publish."""


class FixedLabelResolver:
    """Label resolver double that maps every connection to the same labels.

    Args:
        labels: The labels every lookup returns.
    """

    def __init__(self, labels: SourceLabels = RELEASE_LABELS) -> None:
        self._labels = labels

    async def resolve(self, *, tenant_id: str, source_key: str) -> SourceLabels:
        """Return the fixed labels, whatever the tenant and source key."""
        del tenant_id, source_key
        return self._labels


def build_control_plane(tmp_path: Path) -> IngestionControlPlaneDatabase:
    """Return a SQLite control plane under ``tmp_path`` that creates its schema on connect."""
    return IngestionControlPlaneDatabase(
        SQLAlchemyDBClient(
            backend="sqlite",
            url=prepare_sqlite_database(str(tmp_path / "release.db")),
            pool_size=None,
            max_overflow=None,
            pool_recycle_seconds=1800,
            echo=False,
        ),
        create_schema=True,
    )


async def clear_document_labels(control: IngestionControlPlaneDatabase) -> None:
    """Clear the labels of every ``documents`` row, as on a row written before labels existed."""
    async with control._client.sessions.begin() as session:
        await session.execute(update(DOCUMENTS).values(project_id=None, source_id=None))


def processing_profile() -> ProcessingProfile:
    """Return the processing profile the release fixtures publish under."""
    return ProcessingProfile(
        parser_profile="text-v1",
        normalizer_version="canonical-v1",
        chunk_strategy="route-evidence-v3",
        dense_encoder_profile="dense-v1",
        sparse_encoder_profile="bm25-v1",
        graph_projection_version="graph-v1",
    )


def release_request(
    *,
    source_version: str,
    discovery_decision: SourceAdmissionDecision | None = None,
    force_reprocess: bool = False,
    labels: SourceLabels | None = RELEASE_LABELS,
) -> DocumentReleaseRequest:
    """Return the release request of ``docs/worker.txt`` at ``source_version``.

    Args:
        source_version: Version the source reports for the item.
        discovery_decision: Admission decision discovery already took, if any.
        force_reprocess: Reprocess the document even when it is unchanged.
        labels: Access labels of the run; ``None`` for a run planned before labels existed.

    Returns:
        The request, in the ``default`` tenant.
    """
    return DocumentReleaseRequest(
        tenant_id="default",
        connector_name="local-docs",
        source=SourceRecord(
            id="docs/worker.txt",
            source_type="text/plain",
            locator="file:///docs/worker.txt",
        ),
        source_identity=SourceIdentity(
            tenant_id="default",
            connector_type=ConnectorType.LOCAL,
            connection_id="local-docs",
            source_item_id="docs/worker.txt",
            source_scope_id="docs",
        ),
        admission=AdmissionSnapshot(source_version=source_version),
        processing=processing_profile(),
        discovery_decision=discovery_decision,
        force_reprocess=force_reprocess,
        labels=labels,
    )


@dataclass(slots=True)
class ReleaseResources:
    """The stores and doubles one release pipeline runs against.

    Attributes:
        control: SQLite control plane.
        store: In-memory object store for every artifact.
        parser: Text parser double.
        embed: Deterministic embedding client.
        vectors: In-memory vector repository.
        graph: In-memory knowledge graph.
    """

    control: IngestionControlPlaneDatabase
    store: MemoryObjectStore
    parser: TextParser
    embed: DeterministicEmbedClient
    vectors: InMemoryVectorRepository
    graph: InMemoryKnowledgeGraph


def build_dependencies(
    resources: ReleaseResources,
) -> DocumentReleaseDependencies:
    """Wire the release ports to ``resources`` with a small chunker and a 3-dimension encoder."""
    writer = ImmutableArtifactWriter(resources.store)
    reader = ImmutableArtifactReader(resources.store)
    token_counter = ApproximateTokenCounter()
    chunker = build_chunking_service(
        config=ChunkingConfig(
            configuration_version="3",
            create_route_chunks=True,
        ),
        token_counter=token_counter,
        refiner=SimpleTextRefiner(token_counter),
    )
    representation_encoder = ChunkRepresentationEncoder(
        resources.embed,
        BM25SparseEncoder(SparseEncoderProfile(profile_id="bm25-v1")),
        RepresentationEncodingPolicy(
            logical_model="dense-model",
            dense_profile_id="dense-v1",
            dense_dimension=3,
        ),
    )
    return DocumentReleaseDependencies(
        parser=resources.parser,
        normalizer=DocumentNormalizer(),
        chunker=chunker,
        representations=RepresentationReuseService(representation_encoder),
        control=resources.control,
        raw_artifacts=RawDocumentArtifactRepository(writer, reader),
        canonical_artifacts=CanonicalDocumentArtifactRepository(writer, reader),
        comment_artifacts=CanonicalCommentArtifactRepository(writer, reader),
        table_artifacts=CanonicalTableArtifactRepository(writer, reader),
        chunk_writer=ChunkArtifactWriter(writer, reader),
        chunk_reader=ChunkArtifactReader(reader),
        projection_artifacts=ProjectionArtifactRepository(writer, reader),
        vector_store=VectorProjectionStore(
            resources.vectors,
            VectorProjectionPolicy(dimension=3),
        ),
        graph_store=resources.graph,
        failures=ingestion_failure_classifier(),
    )


def build_release_service(resources: ReleaseResources) -> DocumentReleaseService:
    """Return a release service over ``resources``."""
    return DocumentReleaseService(build_dependencies(resources))


def build_relation_repair_service(
    resources: ReleaseResources,
    dependencies: DocumentReleaseDependencies,
    *,
    max_concurrency: int = 8,
) -> GraphRelationRepairService:
    """Return a relation repair service over ``resources`` and its release dependencies."""
    return GraphRelationRepairService(
        control=resources.control,
        canonical_artifacts=dependencies.canonical_artifacts,
        chunk_reader=dependencies.chunk_reader,
        graph_store=resources.graph,
        max_concurrency=max_concurrency,
    )


def build_release_resources(
    control: IngestionControlPlaneDatabase,
) -> ReleaseResources:
    """Return fresh in-memory stores and doubles around ``control``."""
    return ReleaseResources(
        control=control,
        store=MemoryObjectStore(),
        parser=TextParser(),
        embed=DeterministicEmbedClient(),
        vectors=InMemoryVectorRepository(),
        graph=InMemoryKnowledgeGraph(),
    )


def source_request(task_id: str) -> SourceIngestionRequest:
    """Return the ``local-docs`` source request of run ``task_id``, labelled ``RELEASE_LABELS``."""
    return SourceIngestionRequest(
        tenant_id="default",
        task_id=task_id,
        connector_name="local-docs",
        connector_type=ConnectorType.LOCAL,
        connection_id="local-docs",
        source_scope_id="docs",
        configuration_fingerprint="local-config-v1",
        processing=processing_profile(),
        labels=RELEASE_LABELS,
    )


class SimpleTextRefiner:
    """Refiner double that keeps each piece of text whole as one paragraph split.

    Args:
        token_counter: Counter of the tokens in each split.
    """

    def __init__(self, token_counter: TokenCounter) -> None:
        self._tokens = token_counter

    def split(self, request):
        """Return the request's whole content as one split."""
        from harborrag_core.contracts.chunking import (
            SourceSpan,
            SplitBoundaryKind,
            TextSplit,
        )

        return (
            TextSplit(
                content=request.content,
                token_count=self._tokens.count(request.content),
                source_span=request.source_span or SourceSpan(),
                boundary_kind=SplitBoundaryKind.PARAGRAPH,
                structural_path=request.structural_path,
            ),
        )
