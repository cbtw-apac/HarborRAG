"""Doubles and wiring for running the real document release path in tests.

Test support only, and it ships in the wheel, so nothing outside ``testing`` imports it and
it never imports pytest. Every release stage runs production code. Only the parser, the
refiner and the stores passed in are doubles, so a test chooses where artifacts, points and
graph records go.

Typical usage example:

    stores = ReleaseStores(control, store, ParagraphTextParser(), embed, vectors, graph)
    service = DocumentReleaseService(release_dependencies(stores))
"""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_adapters.repositories.object_store import (
    CanonicalCommentArtifactRepository,
    CanonicalDocumentArtifactRepository,
    CanonicalTableArtifactRepository,
    ChunkArtifactReader,
    ChunkArtifactWriter,
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
    ProjectionArtifactRepository,
    RawDocumentArtifactRepository,
)
from harborrag_core.chunking.tokenization import ApproximateTokenCounter
from harborrag_core.contracts.chunking import (
    SourceSpan,
    SplitBoundaryKind,
    TextRefinementRequest,
    TextSplit,
    TokenCounter,
)
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParsedDocument
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.ingestion import ProcessingProfile, SparseEncoderProfile
from harborrag_core.ports.document_release import DocumentControlPort
from harborrag_core.ports.indexing import KnowledgeGraphRepositoryPort, VectorIndexRepositoryPort
from harborrag_core.ports.model_clients import AsyncHarborEmbedClientProtocol
from harborrag_core.ports.storage import ObjectStorePort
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
from harborrag_engine.ingestion.release.dependencies import (
    DocumentParserPort,
    DocumentReleaseDependencies,
)
from harborrag_runtime.ingestion.failure_classification import ingestion_failure_classifier
from harborrag_runtime.testing.deterministic_embedder import EMBEDDING_DIMENSIONS

SPARSE_PROFILE = SparseEncoderProfile(profile_id="bm25-v1")
"""Profile of the sparse encoder the release path encodes chunks with."""
DENSE_PROFILE_ID = "dense-v1"
"""Dense encoder profile of every chunk representation and of the processing profile."""
_LOGICAL_MODEL = "dense-model"
_CHUNKING_CONFIGURATION = "3"


class ParagraphTextParser:
    """Parser double that turns raw text into one paragraph and counts its calls.

    Attributes:
        calls: Number of documents parsed so far.
    """

    calls: int

    def __init__(self) -> None:
        self.calls = 0

    def parse(self, source: RawDocument, /) -> ParsedDocument:
        """Count the call and return the whole text as one paragraph element."""
        self.calls += 1
        text = source.text()
        return ParsedDocument(
            content=text,
            parser_name="text",
            parser_version="1",
            elements=[DocumentElement(id="paragraph-1", type="paragraph", content=text)],
        )


class SimpleTextRefiner:
    """Refiner double that keeps each piece of text whole, as one paragraph split.

    Args:
        token_counter: Counter of the tokens in each split.
    """

    def __init__(self, token_counter: TokenCounter) -> None:
        self._tokens = token_counter

    def split(self, request: TextRefinementRequest) -> tuple[TextSplit, ...]:
        """Return the request's whole content as one split, whatever its limit."""
        return (
            TextSplit(
                content=request.content,
                token_count=self._tokens.count(request.content),
                source_span=request.source_span or SourceSpan(),
                boundary_kind=SplitBoundaryKind.PARAGRAPH,
                structural_path=request.structural_path,
            ),
        )


@dataclass(frozen=True, slots=True)
class ReleaseStores:
    """The stores and doubles one release path reads and writes.

    Attributes:
        control: Control plane that holds documents and their versions.
        store: Object store for every artifact.
        parser: Parser of each raw document.
        embed: Embedding client of the chunk representations; its vectors must be
            ``EMBEDDING_DIMENSIONS`` wide.
        vectors: Vector repository the evidence points go to.
        graph: Knowledge graph the graph projection goes to.
    """

    control: DocumentControlPort
    store: ObjectStorePort
    parser: DocumentParserPort
    embed: AsyncHarborEmbedClientProtocol
    vectors: VectorIndexRepositoryPort
    graph: KnowledgeGraphRepositoryPort


def processing_profile() -> ProcessingProfile:
    """Return the processing profile the release path publishes under."""
    return ProcessingProfile(
        parser_profile="text-v1",
        normalizer_version="canonical-v1",
        chunk_strategy="route-evidence-v3",
        dense_encoder_profile=DENSE_PROFILE_ID,
        sparse_encoder_profile=SPARSE_PROFILE.profile_id,
        graph_projection_version="graph-v1",
    )


def release_dependencies(stores: ReleaseStores) -> DocumentReleaseDependencies:
    """Wire the release ports to ``stores``, with a small chunker and encoder.

    Args:
        stores: Where the release reads and writes.

    Returns:
        The dependencies a ``DocumentReleaseService`` runs on.
    """
    writer = ImmutableArtifactWriter(stores.store)
    reader = ImmutableArtifactReader(stores.store)
    token_counter = ApproximateTokenCounter()
    chunker = build_chunking_service(
        config=ChunkingConfig(
            configuration_version=_CHUNKING_CONFIGURATION, create_route_chunks=True
        ),
        token_counter=token_counter,
        refiner=SimpleTextRefiner(token_counter),
    )
    encoder = ChunkRepresentationEncoder(
        stores.embed,
        BM25SparseEncoder(SPARSE_PROFILE),
        RepresentationEncodingPolicy(
            logical_model=_LOGICAL_MODEL,
            dense_profile_id=DENSE_PROFILE_ID,
            dense_dimension=EMBEDDING_DIMENSIONS,
        ),
    )
    return DocumentReleaseDependencies(
        parser=stores.parser,
        normalizer=DocumentNormalizer(),
        chunker=chunker,
        representations=RepresentationReuseService(encoder),
        control=stores.control,
        raw_artifacts=RawDocumentArtifactRepository(writer, reader),
        canonical_artifacts=CanonicalDocumentArtifactRepository(writer, reader),
        comment_artifacts=CanonicalCommentArtifactRepository(writer, reader),
        table_artifacts=CanonicalTableArtifactRepository(writer, reader),
        chunk_writer=ChunkArtifactWriter(writer, reader),
        chunk_reader=ChunkArtifactReader(reader),
        projection_artifacts=ProjectionArtifactRepository(writer, reader),
        vector_store=VectorProjectionStore(
            stores.vectors, VectorProjectionPolicy(dimension=EMBEDDING_DIMENSIONS)
        ),
        graph_store=stores.graph,
        failures=ingestion_failure_classifier(),
    )
