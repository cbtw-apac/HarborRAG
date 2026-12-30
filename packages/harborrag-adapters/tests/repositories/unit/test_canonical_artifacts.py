from __future__ import annotations

import json

import pytest

from harborrag_adapters.repositories.object_store import (
    ARTIFACT_BUCKET,
    CanonicalDocumentArtifactRepository,
    ImmutableArtifact,
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
    IngestionArtifactLayout,
    MemoryObjectStore,
    ProjectionArtifactRepository,
)
from harborrag_core.chunking import (
    ChunkKind,
    CitationLocator,
    ConnectorType,
    RecordKind,
    RelationType,
)
from harborrag_core.contracts import HarborConflictError
from harborrag_core.domain import Document, DocumentElement, DocumentProvenance
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
    VectorEvidenceRecord,
    VectorPayload,
)
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId, TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.schemas.vector import SparseVector


def context() -> StorageOperationContext:
    return StorageOperationContext.system(tenant_id="tenant-1")


def canonical_document() -> Document:
    return Document(
        id="document-1",
        title="Release Guide",
        content=[
            DocumentElement(
                id="paragraph-1",
                type="paragraph",
                content="The timeout is 30 seconds.",
            )
        ],
        content_type="confluence_page",
        provenance=DocumentProvenance(
            source="confluence",
            record_id="page-1",
        ),
    )


@pytest.mark.asyncio
async def test_canonical_repository_round_trips_an_immutable_document() -> None:
    store = MemoryObjectStore()
    async with store:
        repository = CanonicalDocumentArtifactRepository(
            ImmutableArtifactWriter(store),
            ImmutableArtifactReader(store),
        )
        reference = await repository.put(
            document_id="document-1",
            document_version_id="version-1",
            document=canonical_document(),
            context=context(),
        )
        replay = await repository.put(
            document_id="document-1",
            document_version_id="version-1",
            document=canonical_document(),
            context=context(),
        )

        assert replay == reference
        assert await repository.get(reference, context=context()) == canonical_document()


@pytest.mark.asyncio
async def test_projection_repository_round_trips_replayable_batches() -> None:
    store = MemoryObjectStore()
    async with store:
        repository = ProjectionArtifactRepository(
            ImmutableArtifactWriter(store),
            ImmutableArtifactReader(store),
        )
        node = GraphNodeRecord(
            node_key="node-1",
            node_kind=KnowledgeNodeKind.DOCUMENT_VERSION,
            entity_type=GraphEntityType.DOCUMENT_VERSION,
            logical_id="document-1",
            ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
            owner_id="tenant-1",
            document_id="document-1",
            document_version_id="version-1",
            source_scope_id="scope-1",
            title="Release Guide",
        )
        relation = GraphEdgeRecord(
            relation_id="relation-1",
            relation_type=RelationType.CONTAINS,
            source_node_key="node-1",
            target_node_key="node-2",
            ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
            owner_id="tenant-1",
            source_scope_id="scope-1",
            document_id="document-1",
            document_version_id="version-1",
            source_relation_version="graph-v1",
            source_explicit=False,
        )
        point = VectorEvidenceRecord(
            point_id="00000000-0000-5000-8000-000000000001",
            tenant_id="tenant-1",
            dense_vector=(0.1, 0.2),
            sparse_vector=SparseVector(indices=[1], values=[1.0]),
            payload=VectorPayload(
                chunk_id="chunk-1",
                logical_chunk_id="logical-chunk-1",
                document_id="document-1",
                document_version_id="version-1",
                record_kind=RecordKind.EVIDENCE,
                chunk_kind=(ChunkKind.TEXT,),
                connector_type=ConnectorType.LOCAL,
                source_scope_id="scope-1",
                content="The timeout is 30 seconds.",
                citation_locator=CitationLocator(source_element_ids=("paragraph-1",)),
                quality_score=1.0,
            ),
        )
        vector_reference = await repository.put_vector_projection(
            document_id="document-1",
            document_version_id="version-1",
            points=(point,),
            context=context(),
        )
        graph_reference = await repository.put_graph_projection(
            document_id="document-1",
            document_version_id="version-1",
            nodes=(node,),
            relations=(relation,),
            context=context(),
        )

        assert await repository.get_vector_projection(
            vector_reference,
            context=context(),
        ) == (point,)
        assert await repository.get_graph_projection(
            graph_reference,
            context=context(),
        ) == ((node,), (relation,))


@pytest.mark.asyncio
async def test_vector_projection_read_skips_retired_route_records() -> None:
    """Replaying an older artifact yields its evidence in the current payload shape.

    Artifacts written before the route collection was retired interleave route points
    with evidence points, carry payload keys the strict model no longer declares, and
    store ``chunk_kind`` as one string. The route points are dropped, not a parse error.
    """
    store = MemoryObjectStore()
    writer = ImmutableArtifactWriter(store)
    reader = ImmutableArtifactReader(store)
    repository = ProjectionArtifactRepository(writer, reader)

    def payload(chunk_id: str, record_kind: str) -> dict[str, object]:
        return {
            "chunk_id": chunk_id,
            "logical_chunk_id": f"logical-{chunk_id}",
            "document_id": "document-1",
            "document_version_id": "version-1",
            "record_kind": record_kind,
            "chunk_kind": "text",
            "connector_type": "local",
            "source_scope_id": "scope-1",
            "content": "The timeout is 30 seconds.",
            "citation_locator": {"source_element_ids": ["paragraph-1"]},
            "quality_score": 1.0,
            "preview": "The timeout...",
            "content_reference": "s3://legacy/ref",
        }

    def record(point_id: str, chunk_id: str, record_kind: str) -> dict[str, object]:
        return {
            "point_id": point_id,
            "tenant_id": "tenant-1",
            "dense_vector": [0.1, 0.2],
            "sparse_vector": {"indices": [1], "values": [1.0]},
            "payload": payload(chunk_id, record_kind),
        }

    legacy_artifact = "\n".join(
        json.dumps(value)
        for value in (
            record("00000000-0000-5000-8000-000000000001", "chunk-route", "route"),
            record("00000000-0000-5000-8000-000000000002", "chunk-evidence", "evidence"),
        )
    )
    reference = await writer.put(
        ImmutableArtifact(
            bucket=ARTIFACT_BUCKET,
            key=IngestionArtifactLayout.vector_projection("document-1", "version-1"),
            payload=legacy_artifact.encode("utf-8"),
            media_type="application/x-ndjson",
            artifact_kind="vector-projection",
        ),
        context=context(),
    )

    records = await repository.get_vector_projection(reference, context=context())

    assert [record.payload.chunk_id for record in records] == ["chunk-evidence"]
    assert all(record.payload.record_kind is RecordKind.EVIDENCE for record in records)
    assert [record.payload.chunk_kind for record in records] == [(ChunkKind.TEXT,)]


@pytest.mark.asyncio
async def test_graph_projection_read_rejects_a_non_mapping_record_value() -> None:
    """A record value that is not an object raises the module's ValueError.

    A hand-edited or corrupted JSONL artifact can hold a bare string there, and
    reading it must not leak a raw TypeError from ``dict(...)``.
    """
    store = MemoryObjectStore()
    writer = ImmutableArtifactWriter(store)
    reader = ImmutableArtifactReader(store)
    repository = ProjectionArtifactRepository(writer, reader)

    malformed_artifact = json.dumps({"record_type": "node", "value": "not-a-mapping"})
    reference = await writer.put(
        ImmutableArtifact(
            bucket=ARTIFACT_BUCKET,
            key=IngestionArtifactLayout.graph_projection("document-1", "version-1"),
            payload=malformed_artifact.encode("utf-8"),
            media_type="application/x-ndjson",
            artifact_kind="graph-projection",
        ),
        context=context(),
    )

    with pytest.raises(ValueError, match="record value is invalid"):
        await repository.get_graph_projection(reference, context=context())


@pytest.mark.asyncio
async def test_graph_projection_read_rejects_an_unknown_record_type() -> None:
    store = MemoryObjectStore()
    writer = ImmutableArtifactWriter(store)
    reader = ImmutableArtifactReader(store)
    repository = ProjectionArtifactRepository(writer, reader)

    malformed_artifact = json.dumps({"record_type": "route", "value": {}})
    reference = await writer.put(
        ImmutableArtifact(
            bucket=ARTIFACT_BUCKET,
            key=IngestionArtifactLayout.graph_projection("document-1", "version-1"),
            payload=malformed_artifact.encode("utf-8"),
            media_type="application/x-ndjson",
            artifact_kind="graph-projection",
        ),
        context=context(),
    )

    with pytest.raises(ValueError, match="record type is invalid"):
        await repository.get_graph_projection(reference, context=context())


@pytest.mark.asyncio
async def test_graph_projection_put_of_a_different_graph_keeps_the_first_one() -> None:
    """A rebuilt version whose node lost its source link gets the stored graph's reference.

    Mutants killed: the second write raising a conflict, which would fail every retry of
    a version stored under the older link rule; the second graph replacing the first.
    """
    store = MemoryObjectStore()
    async with store:
        repository = ProjectionArtifactRepository(
            ImmutableArtifactWriter(store),
            ImmutableArtifactReader(store),
        )
        rebuilt = GraphNodeRecord(
            node_key="node-1",
            node_kind=KnowledgeNodeKind.DOCUMENT_VERSION,
            entity_type=GraphEntityType.DOCUMENT_VERSION,
            logical_id="document-1",
            ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
            owner_id=TenantId("tenant-1"),
            document_id=DocumentId("document-1"),
            document_version_id=DocumentVersionId("version-1"),
            source_scope_id="scope-1",
            title="Release Guide",
        )
        stored = rebuilt.model_copy(update={"attributes": {"source_uri": "s3://bucket/guide"}})

        references = [
            await repository.put_graph_projection(
                document_id="document-1",
                document_version_id="version-1",
                nodes=(node,),
                relations=(),
                context=context(),
            )
            for node in (stored, rebuilt)
        ]

        assert references[1] == references[0]
        assert await repository.get_graph_projection(references[1], context=context()) == (
            (stored,),
            (),
        )


@pytest.mark.asyncio
async def test_canonical_put_conflicts_on_different_bytes_unless_adopting() -> None:
    """A re-parse that differs only in incidental metadata conflicts unless adopted."""
    store = MemoryObjectStore()
    async with store:
        repository = CanonicalDocumentArtifactRepository(
            ImmutableArtifactWriter(store),
            ImmutableArtifactReader(store),
        )
        first = await repository.put(
            document_id="document-1",
            document_version_id="version-1",
            document=canonical_document(),
            context=context(),
        )
        retried = canonical_document()
        retried.provenance.extra["parser_note"] = "second attempt"

        with pytest.raises(HarborConflictError):
            await repository.put(
                document_id="document-1",
                document_version_id="version-1",
                document=retried,
                context=context(),
            )
        adopted = await repository.put(
            document_id="document-1",
            document_version_id="version-1",
            document=retried,
            context=context(),
            adopt_existing=True,
        )

        assert adopted.key == first.key
        assert adopted.sha256 == first.sha256
        assert await repository.get(adopted, context=context()) == canonical_document()
