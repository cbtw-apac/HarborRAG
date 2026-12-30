"""Bounded reader workflows over canonical artifacts, the access final check and graph resolution."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from harborrag_core.chunking import (
    ChunkHierarchy,
    ChunkKind,
    ChunkRecord,
    ChunkSecurity,
    ConnectorType,
    DocumentKind,
    RecordKind,
)
from harborrag_core.contracts.errors import HarborDeadlineExceeded, StorageNotFoundError
from harborrag_core.contracts.reader import DocumentMetadata, EvidenceReadItem
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.ingestion import (
    DocumentIdentityBuilder,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.retrieval import (
    GraphNodeResolutionQuery,
    GraphNodeResolutionResult,
    GraphNodeSelectorKind,
)
from harborrag_core.security import AccessContext
from harborrag_core.security.access_rules import DocumentFacts
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.retrieval.service import readers
from harborrag_engine.retrieval.service.document_catalog import DocumentCatalogReader
from harborrag_engine.retrieval.service.reader_resources import ReaderResources
from harborrag_engine.retrieval.service.readers import ReaderRetrieval
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.testing.retrieval_fakes import (
    GRAPH_SEARCH_CLOSED_REASON,
    SupersedingAccessStore,
    fake_access_store,
    fake_document,
)
from harborrag_runtime.contracts import (
    DocumentContextRequest,
    EvidenceReadRequest,
    EvidenceReadSelector,
    GraphNodeResolveRequest,
)

pytestmark = pytest.mark.unit

ACCESS = AccessContext.system("tenant-1")
CONTEXT = StorageOperationContext.for_access(
    ACCESS, operation_kind="document-metadata", idempotency_key="request-1"
)
OTHER_TENANT = SourceLabels("tenant-2", "prj_test", "src_test")
"""Labels that put ``document-1`` outside every scope of ``tenant-1``."""


def _changing_store(change: DocumentFacts) -> SupersedingAccessStore:
    """Return a store holding ``document-1`` at ``version-1`` until its first lookup, then ``change``."""
    store = SupersedingAccessStore((change,))
    store.put_document(fake_document("document-1", "version-1"))
    return store


def _chunk(chunk_id: str, ordinal: int, content: str) -> ChunkRecord:
    return ChunkRecord(
        strategy_version="strategy-1",
        logical_chunk_id=f"logical-{chunk_id}",
        chunk_id=chunk_id,
        connector_type=ConnectorType.LOCAL,
        document_kind=DocumentKind.LOCAL_FILE,
        record_kind=RecordKind.EVIDENCE,
        chunk_kind=ChunkKind.TEXT,
        tenant_id="tenant-1",
        connection_id="connection-1",
        source_scope_id="source-1",
        source_item_id="guide.md",
        source_version="source-version-1",
        document_id="document-1",
        document_version_id="version-1",
        ordinal=ordinal,
        content=content,
        embedding_text=content,
        search_text=content,
        token_count=3,
        content_hash=f"hash-{chunk_id}",
        hierarchy=ChunkHierarchy(
            document_title="Guide",
            section_path=("Overview",) if ordinal == 0 else ("Details",),
        ),
        security=ChunkSecurity(permission_set_id="public"),
    )


class Vectors:
    """Vector store holding stale projections of ``chunk-1`` and ``chunk-2``."""

    def __init__(self) -> None:
        identity = DocumentIdentityBuilder()
        self.records = {
            item: VectorIndexRecord(
                id=identity.point_id(chunk_id=item),
                tenant_id="tenant-1",
                vector=[1.0],
                payload={
                    "chunk_id": item,
                    "document_id": "document-1",
                    "document_version_id": "version-1",
                    "content": "stale projection text",
                },
            )
            for item in ("chunk-1", "chunk-2")
        }

    async def get_records(self, collection, ids, *, context):
        """Return the stored points among ``ids``."""
        del collection, context
        return [record for record in self.records.values() if record.id in ids]


class Snapshots:
    """Document snapshots: ``document-1`` is active at ``version-1``."""

    async def active_snapshot(self, document_id):
        """Return the snapshot of ``document-1``, or ``None`` for any other document."""
        if document_id != "document-1":
            return None
        return SimpleNamespace(
            document_id=document_id,
            document_version_id="version-1",
            chunk_artifact=object(),
            chunk_index_artifact=object(),
        )


class Chunks:
    """Chunk artifact reader holding the canonical chunks of ``document-1``."""

    def __init__(self) -> None:
        self.values = {
            "chunk-1": _chunk("chunk-1", 0, "Canonical first chunk."),
            "chunk-2": _chunk("chunk-2", 1, "Canonical second chunk."),
        }

    async def get_artifacts(self, chunks, index, *, context):
        """Return an index listing both chunks."""
        del chunks, index, context
        return SimpleNamespace(
            entries=tuple(SimpleNamespace(chunk_id=item) for item in self.values)
        )

    async def get_chunk(self, artifacts, chunk_id, *, context):
        """Return the canonical chunk ``chunk_id``."""
        del artifacts, context
        return self.values[chunk_id]


class Permissions:
    """Topology snapshot reads over ``document-1`` and the granted source scopes.

    Only the graph resolution tests use it, and they stay skipped until the graph-filter
    epic replaces these reads.

    Args:
        source_ids: Source scopes the reader may read.
    """

    def __init__(self, source_ids: tuple[str, ...] = ("source-1",)) -> None:
        self.source_ids = set(source_ids)

    async def allowed_document_ids(self, tenant_id, *, access, limit=10000):
        """Return ``document-1``."""
        del tenant_id, access, limit
        return ("document-1",)

    async def allowed_source_scope_ids(self, tenant_id, *, access, limit=10000):
        """Return the granted source scopes."""
        del tenant_id, access, limit
        return tuple(sorted(self.source_ids))

    async def authorized_document_ids(self, tenant_id, document_ids, *, access):
        """Return every requested document."""
        del tenant_id, access
        return set(document_ids)

    async def authorized_source_scope_ids(self, tenant_id, source_scope_ids, *, access):
        """Return the requested source scopes that are granted."""
        del tenant_id, access
        return set(source_scope_ids) & self.source_ids


def _resources(
    store: InMemoryAccessStore | None = None,
    graph: object | None = None,
    topology: Permissions | None = None,
) -> ReaderResources:
    """Return reader resources whose final check reads ``store``, else ``fake_access_store()``."""
    return ReaderResources(
        vectors=Vectors(),  # type: ignore[arg-type]
        access=AccessService(
            store if store is not None else fake_access_store(),
            AccessServiceOptions(environment="dev"),
        ),
        topology=topology,  # type: ignore[arg-type]
        snapshots=Snapshots(),  # type: ignore[arg-type]
        chunks=Chunks(),  # type: ignore[arg-type]
        sources=None,
        graph=graph,  # type: ignore[arg-type]
    )


def _reader(
    permissions: Permissions | None = None,
    graph: object | None = None,
    *,
    store: InMemoryAccessStore | None = None,
) -> ReaderRetrieval:
    """Return the reader workflows over ``store``, and ``permissions`` for graph resolution."""
    return ReaderRetrieval(_resources(store, graph, permissions))


@pytest.mark.asyncio
async def test_document_catalog_reads_current_metadata_without_content_or_storage_addresses() -> (
    None
):
    """A document's metadata is its active version, title and chunk count, and nothing more."""
    metadata = await DocumentCatalogReader(_resources()).metadata("document-1", CONTEXT)

    assert metadata == DocumentMetadata("document-1", "version-1", "Guide", "source-1", "local", 2)


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            fake_document("document-1", "version-1", labels=OTHER_TENANT), id="access-revoked"
        ),
        pytest.param(fake_document("document-1", "version-2"), id="version-published"),
    ],
)
async def test_document_catalog_rechecks_access_and_version_after_artifact_read(
    change: DocumentFacts,
) -> None:
    """A document whose access or active version changes during the artifact read is hidden.

    Mutant killed: the final check after the artifact read skipped.
    """
    reader = DocumentCatalogReader(_resources(_changing_store(change)))

    assert await reader.metadata("document-1", CONTEXT) is None


@pytest.mark.asyncio
async def test_evidence_read_uses_canonical_artifact_and_never_substitutes_version() -> None:
    """Evidence text comes from the canonical artifact, and a stale version is unavailable."""
    reader = _reader()
    response = await reader.read_evidence(
        EvidenceReadRequest(
            ACCESS,
            (
                EvidenceReadSelector("chunk-1", "document-1", "version-1"),
                EvidenceReadSelector("chunk-2", "document-1", "old-version"),
            ),
        )
    )

    assert response.items[0].text == "Canonical first chunk."
    assert response.items[0].availability == "available"
    assert response.items[1].availability == "unavailable"
    assert response.items[1].text is None


@pytest.mark.asyncio
async def test_a_chunk_read_alone_is_returned_whole_and_a_batch_keeps_its_budget() -> None:
    """Mutant killed: the batch budget applied to one chunk, which then reads as missing."""
    resources = _resources()
    resources.chunks.values["chunk-1"] = _chunk("chunk-1", 0, "x" * 70_000)  # type: ignore[attr-defined]
    reader = ReaderRetrieval(resources)
    large, small = EvidenceReadSelector("chunk-1"), EvidenceReadSelector("chunk-2")

    alone = await reader.read_evidence(EvidenceReadRequest(ACCESS, (large,)))
    batch = await reader.read_evidence(EvidenceReadRequest(ACCESS, (large, small)))

    assert (alone.items[0].availability, len(alone.items[0].text or "")) == ("available", 70_000)
    assert [item.availability for item in batch.items] == ["output_limit", "available"]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_evidence_of_a_tenant_never_ingested_reads_like_an_unknown_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no collection the item is unavailable, after the same permission lookup.

    Mutant killed: the store's not-found error passed on, which HTTP answers with a 500.
    """
    store = fake_access_store()
    resources = _resources(store)

    async def no_collection(*_args: object, **_kwargs: object) -> None:
        raise StorageNotFoundError("no evidence collection")

    monkeypatch.setattr(resources.vectors, "get_records", no_collection)

    response = await ReaderRetrieval(resources).read_evidence(
        EvidenceReadRequest(ACCESS, (EvidenceReadSelector("chunk-1"),))
    )

    assert response.items == (EvidenceReadItem("chunk-1", "unavailable"),)
    assert store.calls["document_facts"] == 1


@pytest.mark.asyncio
async def test_a_slow_store_is_reported_as_a_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutant killed: a bare ``TimeoutError``, which HTTP answers with a 500."""
    monkeypatch.setattr(readers, "_READ_DEADLINE_SECONDS", 0.01)
    resources = _resources()

    async def stalled(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(resources.vectors, "get_records", stalled)

    with pytest.raises(HarborDeadlineExceeded):
        await ReaderRetrieval(resources).read_evidence(
            EvidenceReadRequest(ACCESS, (EvidenceReadSelector("chunk-1"),))
        )


@pytest.mark.acl
@pytest.mark.asyncio
async def test_evidence_read_fails_closed_when_access_changes_before_return() -> None:
    """Evidence whose access is revoked before it is returned is unavailable.

    Mutant killed: the final authority check after the artifact read skipped.
    """
    store = _changing_store(fake_document("document-1", "version-1", labels=OTHER_TENANT))
    response = await _reader(store=store).read_evidence(
        EvidenceReadRequest(ACCESS, (EvidenceReadSelector("chunk-1"),))
    )

    assert response.items[0].availability == "unavailable"
    assert response.items[0].text is None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_evidence_read_of_an_orphan_point_is_unavailable() -> None:
    """A point whose document has no row in the permission store reads as unavailable.

    The vectors, snapshots and chunk artifacts all hold ``document-1``; only the permission
    store lacks it, as for a point left behind by a document with no PostgreSQL row. The
    same read with the document in the store returns it.

    Mutant killed: both final checks skipped, which serves the orphan point's canonical text.
    The check after the artifact read alone still drops the orphan.
    """
    selectors = (EvidenceReadSelector("chunk-1"),)

    orphan = await _reader(store=InMemoryAccessStore()).read_evidence(
        EvidenceReadRequest(ACCESS, selectors)
    )
    known = await _reader().read_evidence(EvidenceReadRequest(ACCESS, selectors))

    assert orphan.items == (EvidenceReadItem("chunk-1", "unavailable"),)
    assert known.items[0].availability == "available"


@pytest.mark.asyncio
async def test_document_context_is_ordered_paged_and_version_bound() -> None:
    """The title comes from the window's own chunks, on every page."""
    reader = _reader()
    first = await reader.document_context(
        DocumentContextRequest(ACCESS, "document-1", limit=1, include_outline=True)
    )
    second = await reader.document_context(
        DocumentContextRequest(
            ACCESS,
            "document-1",
            expected_document_version_id="version-1",
            offset=first.next_offset or 0,
            limit=1,
        )
    )
    changed = await reader.document_context(
        DocumentContextRequest(
            ACCESS,
            "document-1",
            expected_document_version_id="old-version",
        )
    )

    assert [item.chunk_id for item in first.chunks] == ["chunk-1"]
    assert first.next_offset == 1
    assert [item.chunk_id for item in second.chunks] == ["chunk-2"]
    assert first.document_title == second.document_title == "Guide"
    assert changed.outcome == "version_changed"
    assert changed.chunks == ()
    assert changed.document_title is None


def _graph_node(key: str, scope: str) -> GraphNodeRecord:
    return GraphNodeRecord(
        node_key=key,
        node_kind=KnowledgeNodeKind.SOURCE_ENTITY,
        entity_type=GraphEntityType.GITHUB_REPOSITORY,
        logical_id=key,
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id="tenant-1",
        source_scope_id=scope,
        title="Payments",
    )


class ResolutionGraph:
    """Graph store that applies the access scope before limiting, and keeps the query."""

    def __init__(self, candidates: tuple[GraphNodeRecord, ...]) -> None:
        self.candidates = candidates
        self.query = None

    async def resolve_nodes(self, query, *, context):
        """Keep the query and return the candidates its access scope admits, up to its limit."""
        del context
        self.query = query
        candidates = self.candidates
        if query.access_scope is not None:
            documents = set(query.access_scope.document_ids)
            sources = set(query.access_scope.source_scope_ids)
            candidates = tuple(
                node
                for node in candidates
                if (
                    (node.document_id is not None and str(node.document_id) in documents)
                    or (
                        node.document_id is None
                        and node.source_scope_id is not None
                        and node.source_scope_id in sources
                    )
                    or (
                        node.ownership_scope == GraphOwnershipScope.TENANT
                        and query.access_scope.tenant_visible
                    )
                )
            )
        return GraphNodeResolutionResult(
            candidates=candidates[: query.limit],
            truncated=len(candidates) > query.limit,
        )


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_graph_resolution_applies_acl_before_overfetching_title_collisions() -> None:
    """Resolution over-fetches past hidden title collisions and returns the visible node."""
    graph = ResolutionGraph((_graph_node("hidden", "source-2"), _graph_node("visible", "source-1")))
    response = await _reader(Permissions(), graph).resolve_graph_nodes(
        GraphNodeResolveRequest(
            ACCESS,
            GraphNodeResolutionQuery(
                selector_kind=GraphNodeSelectorKind.EXACT_TITLE,
                value="Payments",
                limit=1,
            ),
        )
    )

    assert graph.query.limit == 100
    assert [item.node_key for item in response.candidates] == ["visible"]


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_hidden_title_collisions_cannot_consume_the_resolution_limit() -> None:
    """Hidden title collisions do not use up the resolution limit."""
    hidden = tuple(_graph_node(f"hidden-{index:03}", "source-2") for index in range(101))
    graph = ResolutionGraph((*hidden, _graph_node("visible", "source-1")))

    response = await _reader(Permissions(), graph).resolve_graph_nodes(
        GraphNodeResolveRequest(
            ACCESS,
            GraphNodeResolutionQuery(
                selector_kind=GraphNodeSelectorKind.EXACT_TITLE,
                value="Payments",
                limit=1,
            ),
        )
    )

    assert [item.node_key for item in response.candidates] == ["visible"]
    assert response.truncated is False
    assert graph.query.access_scope.source_scope_ids == ("source-1",)


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_graph_resolution_filters_requested_scopes_before_graph_selection() -> None:
    """Requested scopes the reader cannot read are dropped before the graph query."""
    graph = ResolutionGraph((_graph_node("visible", "source-1"),))
    await _reader(Permissions(), graph).resolve_graph_nodes(
        GraphNodeResolveRequest(
            ACCESS,
            GraphNodeResolutionQuery(
                selector_kind=GraphNodeSelectorKind.PROVIDER_ID,
                value="visible",
                source_scope_ids=("source-2", "source-1"),
            ),
        )
    )

    assert graph.query.source_scope_ids == ("source-1",)
