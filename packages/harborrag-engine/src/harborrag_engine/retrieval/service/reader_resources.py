"""Dependencies shared by bounded reader use cases."""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_core.ports.artifacts import ChunkArtifactReaderPort
from harborrag_core.ports.storage import VectorRepositoryPort
from harborrag_core.ports.summary_projection import SummaryReaderPort
from harborrag_core.topology.search import TopologySearchPort
from harborrag_engine.security import AccessService

from .contracts import DocumentSnapshotReader, KnowledgeGraphReader, SourceCatalogReader
from .document_refs import DocumentRefResolver


@dataclass(frozen=True, slots=True)
class ReaderResources:
    """Dependencies shared by the bounded reader use cases.

    Attributes:
        vectors: Vector repository holding evidence points.
        access: Final check every result read by ID passes before it is returned.
        topology: Canonical topology authority, when configured.
        snapshots: Active document snapshot reader, when configured.
        chunks: Immutable chunk artifact reader.
        sources: Readable source catalog, when configured.
        graph: Knowledge graph, when configured.
        summaries: Summary views, when configured.
        object_store_hosts: Hosts whose links no citation may show.
        document_refs: Completes document references; ``None`` leaves legacy gaps null.
    """

    vectors: VectorRepositoryPort
    access: AccessService
    topology: TopologySearchPort | None
    snapshots: DocumentSnapshotReader | None
    chunks: ChunkArtifactReaderPort
    sources: SourceCatalogReader | None
    graph: KnowledgeGraphReader | None
    summaries: SummaryReaderPort | None = None
    object_store_hosts: frozenset[str] = frozenset()
    document_refs: DocumentRefResolver | None = None
