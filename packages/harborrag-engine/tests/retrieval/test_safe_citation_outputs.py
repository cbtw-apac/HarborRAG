"""Every evidence output carries a citation locator stripped of storage and signed links."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import pytest

from harborrag_core.chunking import (
    ChunkKind,
    ChunkRecord,
    ChunkSecurity,
    CitationLocator,
    ConnectorType,
    DocumentKind,
    RecordKind,
)
from harborrag_core.contracts.reader import (
    DocumentContextRequest,
    EvidenceReadRequest,
    EvidenceReadSelector,
)
from harborrag_core.indexing import VectorSearchResult
from harborrag_core.schemas.ids import ChunkId, DocumentId, DocumentVersionId, TenantId
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.retrieval.service.document_context import DocumentContextReader
from harborrag_engine.retrieval.service.immutable_evidence import ImmutableEvidenceReader
from harborrag_engine.retrieval.service.result_loader import EvidenceResultLoader
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.testing.retrieval_fakes import (
    TopologyVectors,
    fake_access_store,
    reader_access,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

SIGNED_URI = "https://minio.example.test/artifacts/k?X-Amz-Signature=abc&X-Amz-Credential=c"
UNSIGNED_URI = "https://minio.example.test/artifacts/k"
ACCESS = reader_access()
CONTEXT = StorageOperationContext.for_access(
    ACCESS, operation_kind="evidence-read", idempotency_key="request-1"
)


def _chunk() -> ChunkRecord:
    """Return ``chunk-1`` of ``document-1`` at ``version-1``, cited by a signed MinIO URL."""
    return ChunkRecord(
        strategy_version="strategy-1",
        logical_chunk_id=ChunkId("logical-1"),
        chunk_id=ChunkId("chunk-1"),
        connector_type=ConnectorType.LOCAL,
        document_kind=DocumentKind.LOCAL_FILE,
        record_kind=RecordKind.EVIDENCE,
        chunk_kind=ChunkKind.TEXT,
        tenant_id=TenantId("tenant-1"),
        connection_id="connection-1",
        source_scope_id="source-1",
        source_item_id="guide.md",
        source_version="source-version-1",
        document_id=DocumentId("document-1"),
        document_version_id=DocumentVersionId("version-1"),
        ordinal=0,
        content="Alpha depends on Beta.",
        embedding_text="Alpha depends on Beta.",
        search_text="Alpha depends on Beta.",
        token_count=4,
        content_hash="hash-1",
        citation_locator=CitationLocator(uri=SIGNED_URI, page_start=2, page_end=2),
        security=ChunkSecurity(permission_set_id="public"),
    )


class _Artifacts:
    """Snapshot and chunk artifact reader holding ``_chunk()`` as the active version."""

    async def active_snapshot(self, document_id: str) -> SimpleNamespace:
        """Return the snapshot of ``version-1``."""
        del document_id
        return SimpleNamespace(
            document_version_id="version-1", chunk_artifact=object(), chunk_index_artifact=object()
        )

    async def get_artifacts(self, chunks: object, index: object, *, context: object) -> object:
        """Return an index listing ``chunk-1``."""
        del chunks, index, context
        return SimpleNamespace(entries=(SimpleNamespace(chunk_id="chunk-1"),))

    async def get_chunk(self, artifacts: object, chunk_id: str, *, context: object) -> ChunkRecord:
        """Return ``_chunk()``."""
        del artifacts, chunk_id, context
        return _chunk()


def _resources() -> SimpleNamespace:
    """Return reader resources whose final check keeps ``chunk-1``, served from its artifacts.

    The fake permission store holds ``document-1`` at ``version-1``, inside ``ACCESS``.
    """
    artifacts = _Artifacts()
    return SimpleNamespace(
        vectors=TopologyVectors(),
        access=AccessService(fake_access_store(), AccessServiceOptions(environment="dev")),
        snapshots=artifacts,
        chunks=artifacts,
    )


async def _search_result() -> object:
    payload = {
        "chunk_id": "chunk-1",
        "document_id": "document-1",
        "document_version_id": "version-1",
        "record_kind": "evidence",
        "chunk_kind": ["text"],
        "connector_type": "local",
        "content": "Alpha depends on Beta.",
        "citation_locator": {"uri": SIGNED_URI, "page_start": 2, "page_end": 2},
    }
    candidate = VectorSearchResult(id="point-1", score=0.9, raw_score=0.9, payload=payload)
    return EvidenceResultLoader.result(candidate).metadata["citation_locator"]


async def _evidence_read() -> object:
    reader = ImmutableEvidenceReader(_resources())  # type: ignore[arg-type]  # structural double
    request = EvidenceReadRequest(ACCESS, (EvidenceReadSelector("chunk-1"),))
    (item,) = await reader.read(request, CONTEXT)
    return item.citation_locator


async def _document_context() -> object:
    reader = DocumentContextReader(_resources())  # type: ignore[arg-type]  # structural double
    response = await reader.read(DocumentContextRequest(ACCESS, "document-1"), "request-1", CONTEXT)
    (chunk,) = response.chunks
    return chunk.citation_locator


OUTPUTS: dict[str, Callable[[], Awaitable[object]]] = {
    "search_result": _search_result,
    "evidence_read": _evidence_read,
    "document_context": _document_context,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", list(OUTPUTS))
async def test_evidence_outputs_carry_only_safe_locators(surface: str) -> None:
    """A signed MinIO URL in a payload or chunk reaches the output without its signature.

    Mutant killed: one of the three surfaces left raw, such as ``_available_item`` in
    ``immutable_evidence.py`` dumping ``chunk.citation_locator`` as it is today.
    """
    locator = await OUTPUTS[surface]()

    assert isinstance(locator, dict)
    assert "X-Amz" not in repr(locator)
    assert "?" not in repr(locator)
    assert locator["uri"] == UNSIGNED_URI
    assert locator["page_start"] == 2
