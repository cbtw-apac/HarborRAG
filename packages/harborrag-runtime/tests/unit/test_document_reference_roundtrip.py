"""Exercise all three reader tools against SQLite, embedded Qdrant and JSONL artifacts."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from topology_service_support import Harness

from harborrag_adapters.repositories.object_store import ChunkArtifactReader, ChunkArtifactWriter
from harborrag_adapters.repositories.vector.qdrant.config import (
    QdrantDeployment,
    QdrantVectorConfig,
)
from harborrag_adapters.repositories.vector.qdrant.repository import QdrantVectorRepository
from harborrag_core.base import utc_now
from harborrag_core.chunking import (
    ChunkHierarchy,
    ChunkKind,
    ChunkRecord,
    ChunkSecurity,
    CitationLocator,
    ConnectorType,
    DocumentKind,
    RecordKind,
)
from harborrag_core.domain.document_ref import DocumentIdentity, draft_from_chunk
from harborrag_core.indexing import VectorIndexRecord, VectorIndexSpec
from harborrag_core.ingestion import (
    DocumentIdentityBuilder,
    DocumentVersionCandidate,
    DocumentVersionSnapshot,
    DocumentVersionState,
    ProjectionManifest,
)
from harborrag_core.schemas.ids import ChunkId, TenantId
from harborrag_core.storage import StorageOperationContext
from harborrag_core.topology.permissions import ResolvedPermissionSnapshot
from harborrag_engine.retrieval.service.document_refs import DocumentRefResolver
from harborrag_engine.retrieval.service.permissions import RetrievalPermissions
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import policy, resources
from harborrag_engine.tools.reader_tools import FetchEvidenceTool, GetDocumentContextTool
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_runtime.retrieval.facades import KnowledgeFacade, RetrievalFacade

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]
CONTEXT = StorageOperationContext.system("DEFAULT")
PAGE = "https://docs.example.test/view?pageId=42"
SIGNED = f"{PAGE}&token=synthetic-secret#fragment"


async def _publish_attachment(harness: Harness, parent: DocumentVersionCandidate) -> ChunkRecord:
    """Publish a sibling source item with a real range index and attachment metadata."""
    identity = DocumentIdentityBuilder()
    source = parent.source_identity.model_copy(update={"source_item_id": "page/attachments/1"})
    document = identity.document_id(
        tenant_id=source.tenant_id,
        connector_type=source.connector_type,
        connection_id=source.connection_id,
        source_item_id=source.source_item_id,
    )
    fingerprints = parent.fingerprints
    version = identity.document_version_id(
        document_id=document,
        canonical_content_hash=fingerprints.canonical_content_hash,
        retrieval_metadata_hash=fingerprints.retrieval_metadata_hash,
        processing_fingerprint=fingerprints.processing_fingerprint,
    )
    chunk = ChunkRecord(
        strategy_version="c1",
        logical_chunk_id=ChunkId("logical-file"),
        chunk_id=ChunkId("chunk-file"),
        connector_type=ConnectorType.LOCAL,
        document_kind=DocumentKind.ATTACHMENT,
        record_kind=RecordKind.EVIDENCE,
        chunk_kind=ChunkKind.TEXT,
        tenant_id=TenantId("DEFAULT"),
        connection_id=source.connection_id,
        source_scope_id=source.source_scope_id,
        source_item_id=source.source_item_id,
        source_version="one",
        document_id=document,
        document_version_id=version,
        ordinal=0,
        content="Harbor is a service.",
        embedding_text="Harbor",
        search_text="Harbor",
        content_hash="content",
        token_count=5,
        security=ChunkSecurity(permission_set_id="public"),
        hierarchy=ChunkHierarchy(document_title="Guide", section_path=("Overview",)),
        citation_locator=CitationLocator(uri=SIGNED, page_start=3, page_end=3),
        metadata={
            "parent_source_item_id": parent.source_identity.source_item_id,
            "web_url": SIGNED,
        },
    )
    artifacts = await ChunkArtifactWriter(harness.writer, harness.reader).put(
        document_id=document,
        document_version_id=version,
        chunks=[chunk],
        context=CONTEXT,
    )
    await harness.permit(document)
    repo = harness.control.document_versions
    await repo.create_candidate(
        DocumentVersionCandidate(
            document_id=document,
            document_version_id=version,
            source_identity=source,
            fingerprints=fingerprints,
        )
    )
    await repo.transition(version, DocumentVersionState.RAW_CAPTURED)
    await repo.transition(version, DocumentVersionState.CANONICAL_READY)
    for column, artifact in (
        ("chunk_artifact", artifacts.chunks),
        ("chunk_index_artifact", artifacts.index),
    ):
        await repo.transition(
            version, DocumentVersionState.CHUNKS_READY, artifact_column=column, artifact=artifact
        )
    await repo.transition(version, DocumentVersionState.REPRESENTATIONS_READY)
    await repo.transition(version, DocumentVersionState.PROJECTIONS_STAGED)
    await repo.save_projection_manifest(
        ProjectionManifest(
            document_id=document,
            document_version_id=version,
            evidence_point_ids=(identity.point_id(chunk_id=chunk.chunk_id),),
            chunk_ids=(chunk.chunk_id,),
        )
    )
    await repo.mark_verified(version)
    await harness.control.publisher.publish(
        document_id=document, candidate_document_version_id=version
    )
    return chunk


@dataclass
class ReferenceReader:
    """Read through the runtime with an optional state change inside identity resolution."""

    harness: Harness
    chunk: ChunkRecord
    parent_id: str
    vectors: QdrantVectorRepository
    on_lookup: Callable[[], Awaitable[None]] | None = None
    lookups: int = 0

    async def active_snapshot(self, document_id: str) -> DocumentVersionSnapshot | None:
        """Use the current SQLite publication for every snapshot check."""
        return await self.harness.control.document_versions.active_snapshot(document_id)

    async def document_identities(
        self, tenant_id: str, document_ids: Sequence[str], parent_source_keys: Sequence[str] = ()
    ) -> dict[str, DocumentIdentity]:
        """Change the authority after the real SQL lookup, before returning to the reader."""
        identities = await self.harness.control.document_versions.document_identities(
            tenant_id, document_ids, parent_source_keys
        )
        if self.on_lookup:
            await self.on_lookup()
        self.lookups += 1
        return identities

    async def _retrieval_service(self) -> RuntimeRetrievalService:
        control = self.harness.control
        return RuntimeRetrievalService(
            resources=replace(
                resources(
                    vectors=self.vectors,
                    chunks=ChunkArtifactReader(self.harness.reader),
                    active_versions=control.document_versions,
                ),
                topology_repository=control.topology,
                document_snapshots=self,
            ),
            policy=policy(),
        )

    async def call(self, tool: str) -> dict[str, object]:
        """Call a reader tool as the same principal for every path."""
        if tool == "search":
            return await VectorSearchTool(reader=RetrievalFacade(self)).call(
                {"tenant_id": "DEFAULT", "query": "Harbor", "lane": "dense"}, principal_id="reader"
            )
        if tool == "fetch":
            return await FetchEvidenceTool(knowledge=KnowledgeFacade(self)).call(
                {"tenant_id": "DEFAULT", "items": [{"chunk_id": self.chunk.chunk_id}]},
                principal_id="reader",
            )
        return await GetDocumentContextTool(knowledge=KnowledgeFacade(self)).call(
            {"tenant_id": "DEFAULT", "document_id": self.chunk.document_id}, principal_id="reader"
        )


@pytest_asyncio.fixture
async def reader(tmp_path: Path) -> AsyncIterator[ReferenceReader]:
    """Store a legacy point missing connection and title alongside the richer artifact."""
    async with Harness(tmp_path) as harness:
        parent = await harness.publish()
        chunk = await _publish_attachment(harness, parent)
        point = VectorIndexRecord(
            id=DocumentIdentityBuilder().point_id(chunk_id=chunk.chunk_id),
            tenant_id=chunk.tenant_id,
            vector=[1.0, 0.0, 0.0],
            payload={
                "document_id": chunk.document_id,
                "document_version_id": chunk.document_version_id,
                "chunk_id": chunk.chunk_id,
                "connector_type": "local",
                "record_kind": "evidence",
                "chunk_kind": ["text"],
                "content": chunk.content,
                "section_path": "Overview",
                "citation_locator": {
                    "uri": SIGNED,
                    "page_start": 3,
                    "page_end": 3,
                    "extra": "file:///private",
                },
                "web_url": SIGNED,
                "parent_source_item_id": "page",
            },
        )
        vectors = QdrantVectorRepository(QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED))
        await vectors.connect()
        try:
            await vectors.ensure_index(
                VectorIndexSpec(
                    index_name="evidence", dimension=3, metadata_indexes=["document_id"]
                ),
                context=CONTEXT,
            )
            await vectors.upsert_records("evidence", [point], context=CONTEXT)
            yield ReferenceReader(harness, chunk, parent.document_id, vectors)
        finally:
            await vectors.close()


@pytest.mark.parametrize(
    ("tool", "key"), [("search", "results"), ("fetch", "items"), ("context", "chunks")]
)
async def test_tool_sanitizes_both_links(reader: ReferenceReader, tool: str, key: str) -> None:
    """Keep the page and location while dropping credentials from the whole response."""
    response = await reader.call(tool)
    assert response["ok"] is True
    serialized = json.dumps(response)
    assert "synthetic-secret" not in serialized
    assert "file:///private" not in serialized
    rows = response[key]
    assert isinstance(rows, list) and len(rows) == 1
    hit = rows[0]
    locator = hit.get("metadata", hit)["citation_locator"]
    assert locator["uri"] == hit["document"]["url"] == PAGE
    assert locator["page_start"] == hit["document"]["page"] == 3
    assert hit["document"]["parent_document_id"] == reader.parent_id
    assert hit["document"]["connection_id"] == "files"
    assert hit["document"]["section_path"] == ["Overview"]
    assert reader.lookups == 1


async def test_fetch_and_context_use_the_same_canonical_reference(reader: ReferenceReader) -> None:
    """A legacy point may locate a chunk without knowing its title or kind."""
    items = (await reader.call("fetch"))["items"]
    chunks = (await reader.call("context"))["chunks"]
    assert isinstance(items, list) and isinstance(chunks, list)
    ref = items[0]["document"]
    assert ref == chunks[0]["document"]
    assert ref["title"] == items[0]["document_title"] == "Guide"
    assert ref["document_kind"] == "attachment"


@pytest.mark.parametrize("tool", ["search", "fetch", "context"])
@pytest.mark.parametrize("change", ["revoke", "republish"])
async def test_authority_changes_during_enrichment(
    reader: ReferenceReader, tool: str, change: str
) -> None:
    """Reject the old chunk if access or publication changes while resolving its parent."""

    async def change_authority() -> None:
        if change == "republish":
            await reader.harness.publish("two", item=reader.chunk.source_item_id)
            return
        now = utc_now()
        await reader.harness.control.topology.set_permissions(
            ResolvedPermissionSnapshot(
                tenant_id="DEFAULT",
                resource_kind="document",
                resource_id=reader.chunk.document_id,
                revision="acl-2",
                resolved_at=now,
                expires_at=now + timedelta(hours=1),
                known=True,
                processing_allowed=True,
                public=False,
            )
        )

    reader.on_lookup = change_authority
    response = await reader.call(tool)
    assert reader.lookups == 1
    assert response["ok"] is True
    if tool == "search":
        assert response["results"] == []
    elif tool == "fetch":
        items = response["items"]
        assert isinstance(items, list)
        assert items[0]["availability"] == "unavailable"
        assert items[0]["document"] is None
        assert items[0]["text"] is None
    else:
        assert response["outcome"] == "unavailable"
        assert response["chunks"] == []


async def test_parent_requires_a_permission_repository(reader: ReferenceReader) -> None:
    """Withhold a resolved parent when the embedding caller has no ACL repository."""
    resolver = DocumentRefResolver(reader, RetrievalPermissions(None))
    [ref] = await resolver.resolve(CONTEXT, [draft_from_chunk(reader.chunk)])
    assert reader.lookups == 1
    assert ref.parent_document_id is None


async def test_search_skips_lookup_for_unknown_kind(reader: ReferenceReader) -> None:
    """Skip backfill when all recoverable identity fields are present in the point."""
    point_id = DocumentIdentityBuilder().point_id(chunk_id=reader.chunk.chunk_id)
    [point] = await reader.vectors.get_records("evidence", [point_id], context=CONTEXT)
    payload = dict(point.payload)
    payload.pop("parent_source_item_id")
    payload.update(
        connection_id="files", source_item_id=reader.chunk.source_item_id, source_scope_id="scope"
    )
    updated = point.model_copy(update={"payload": payload})
    await reader.vectors.upsert_records("evidence", [updated], context=CONTEXT)
    results = (await reader.call("search"))["results"]
    assert isinstance(results, list) and len(results) == 1
    assert results[0]["document"]["document_kind"] is None
    assert reader.lookups == 0
