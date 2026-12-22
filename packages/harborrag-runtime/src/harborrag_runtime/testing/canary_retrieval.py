"""The real retrieval engine of the canary worlds, over the stores each one picks.

Test support only, and it ships in the wheel, so nothing outside ``testing`` imports it and
it never imports pytest. Both canary worlds build their retrieval here, so a search runs the
same production engine whether the world loaded its points itself or through the release
path.

Typical usage example:

    assembled = canary_retrieval(resources, telemetry=RecordingTelemetry(drops))
    report = await assembled.retrieval.retrieve(query, tenant_id=tenant, top_k=20, access=ctx)
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass

from harborrag_adapters.repositories.errors import HarborStorageError
from harborrag_adapters.repositories.vector.qdrant import (
    QdrantDBClient,
    QdrantDeployment,
    QdrantVectorConfig,
    QdrantVectorRepository,
)
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.ports.indexing import VectorIndexRepositoryPort
from harborrag_core.security.canary_corpus import CanaryCorpus
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import EVIDENCE_INDEX
from harborrag_engine.retrieval.service.contracts import (
    RetrievalPolicy,
    RetrievalResources,
    RetrievalStep,
    RetrievalTelemetry,
)
from harborrag_engine.retrieval.service.document_catalog import DocumentCatalogReader
from harborrag_engine.retrieval.service.reader_resources import ReaderResources
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import DropReason
from harborrag_runtime.retrieval.facades import KnowledgeFacade, RetrievalFacade
from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRuntime
from harborrag_runtime.testing.deterministic_embedder import EMBEDDING_DIMENSIONS

CANARY_EMBEDDING_MODEL = "canary-embed"
"""Logical embedding model the canary retrieval embeds queries with."""
SCAN_PAGE = 256
"""Points read per page when a canary world lists a tenant's points."""
_RECORDED_CALLS = frozenset(
    {"query_points", "query_batch_points", "facet", "retrieve", "scroll", "count"}
)
"""Raw Qdrant calls that read points: searches, facets, reads by ID, scans and counts.

Recording every one keeps a new read path from bypassing the recorder.
"""


class _RecordingRaw:
    """A raw Qdrant client that records the arguments of every call that reads points.

    Args:
        raw: The connected raw client.
        calls: List that receives each call's keyword arguments.
    """

    def __init__(self, raw: object, calls: list[dict[str, object]]) -> None:
        self._raw = raw
        self._calls = calls

    def __getattr__(self, name: str) -> object:
        """Return the raw client's attribute, recording the call when it reads points."""
        attribute = getattr(self._raw, name)
        if name not in _RECORDED_CALLS:
            return attribute

        async def recorded(**kwargs: object) -> object:
            self._calls.append(dict(kwargs))
            return await attribute(**kwargs)

        return recorded


class RecordingQdrantClient(QdrantDBClient):
    """A Qdrant database client whose raw client records every call that reads points.

    Args:
        config: Configuration of the Qdrant to connect to.
        calls: List that receives each recorded call's keyword arguments.
    """

    def __init__(self, config: QdrantVectorConfig, calls: list[dict[str, object]]) -> None:
        super().__init__(
            deployment=config.deployment,
            url=config.url,
            path=config.path,
            api_key=None,
            prefer_grpc=config.prefer_grpc,
            operation_timeout_seconds=config.operation_timeout_seconds,
        )
        self._calls = calls

    @property
    def raw(self) -> _RecordingRaw:
        """The connected raw client, wrapped so every point read is recorded."""
        return _RecordingRaw(super().raw, self._calls)


class RecordingTelemetry:
    """Retrieval telemetry that keeps every final-check drop count and traces nothing.

    Args:
        drops: List that receives each mapping ``record_final_check_drops`` gets.
    """

    def __init__(self, drops: list[Mapping[DropReason, int]]) -> None:
        self._drops = drops

    def record_final_check_drops(self, dropped: Mapping[DropReason, int]) -> None:
        """Keep the mapping exactly as the retrieval service passed it."""
        self._drops.append(dropped)

    def retrieval_step(self, step: RetrievalStep) -> AbstractContextManager[object]:
        """Return a context that traces nothing."""
        del step
        return nullcontext()


class _RetrievalOwner:
    """The owner a facade opens its retrieval service through.

    Args:
        service: The world's retrieval service.
    """

    def __init__(self, service: RuntimeRetrievalService) -> None:
        self._service = service

    async def _retrieval_service(self) -> RuntimeRetrievalService:
        """Return the world's retrieval service."""
        return self._service


@dataclass(frozen=True)
class CanaryRetrieval:
    """The real retrieval engine of a canary world and the readers built over it.

    Attributes:
        retrieval: Retrieval engine over the world's stores and access service.
        knowledge: Knowledge facade over ``retrieval``, for evidence and document context
            reads by ID and for the source listing.
        catalog: Document metadata reader over the same vectors, access service, snapshots
            and chunks.
    """

    retrieval: RuntimeRetrievalService
    knowledge: KnowledgeFacade
    catalog: DocumentCatalogReader


def canary_retrieval(
    resources: RetrievalResources,
    *,
    telemetry: RetrievalTelemetry | None = None,
    over_fetch_factor: int = 3,
) -> CanaryRetrieval:
    """Build the real retrieval engine and its readers over a world's stores.

    The engine embeds queries ``EMBEDDING_DIMENSIONS`` wide with ``CANARY_EMBEDDING_MODEL``.
    The document catalog reads no topology, source catalog or graph.

    Args:
        resources: The world's stores, embedder, sparse encoder and access service. The
            sparse encoder's profile must match the one the points were encoded with.
        telemetry: Where final-check drops go; ``None`` drops them.
        over_fetch_factor: Hits the first search pass reads per wanted passage, from 1 to 10.

    Returns:
        The engine, its knowledge facade and its document catalog.
    """
    retrieval = RuntimeRetrievalService(
        resources=resources,
        policy=RetrievalPolicy(
            embedding_model=CANARY_EMBEDDING_MODEL,
            embedding_dimensions=EMBEDDING_DIMENSIONS,
            over_fetch_factor=over_fetch_factor,
        ),
        telemetry=telemetry,
    )
    catalog = DocumentCatalogReader(
        ReaderResources(
            vectors=resources.vector_repository,
            access=resources.access,
            topology=None,
            snapshots=resources.document_snapshots,
            chunks=resources.chunk_reader,
            sources=None,
            graph=None,
        )
    )
    return CanaryRetrieval(retrieval, KnowledgeFacade(_RetrievalOwner(retrieval)), catalog)


def canary_runtime(
    retrieval: RuntimeRetrievalService, knowledge: KnowledgeFacade, chat: FakeChatFacade
) -> FakeRuntime:
    """Return a runtime handle whose facades read a canary world's retrieval engine.

    Args:
        retrieval: The world's retrieval engine.
        knowledge: The world's knowledge facade.
        chat: Chat model double of the runtime.

    Returns:
        A ``FakeRuntime`` whose ``retrieval`` is a real ``RetrievalFacade`` over
        ``retrieval``, and whose ``knowledge`` is ``knowledge``.
    """
    return FakeRuntime(chat, RetrievalFacade(_RetrievalOwner(retrieval)), knowledge=knowledge)


def canary_vector_config(qdrant_url: str | None) -> QdrantVectorConfig:
    """Return an embedded in-memory Qdrant, or the server under a random namespace.

    Args:
        qdrant_url: Qdrant server to use, or ``None`` for an embedded in-memory Qdrant.

    Returns:
        The configuration; on a server, collections get a random ``acl_<hex>`` prefix.
    """
    if qdrant_url is None:
        return QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED)
    return QdrantVectorConfig(
        url=qdrant_url,
        prefer_grpc=False,
        namespace_prefix=f"acl_{secrets.token_hex(6)}",
    )


async def delete_canary_collections(
    repository: QdrantVectorRepository, corpus: CanaryCorpus
) -> None:
    """Delete every tenant's evidence collection, trying each one in turn.

    A missing collection is skipped.

    Args:
        repository: The world's vector repository.
        corpus: Corpus whose tenants own the collections.

    Raises:
        ExceptionGroup: One or more deletes failed in storage; each failure is in the group.
    """
    failures: list[HarborStorageError] = []
    for tenant in corpus.tenants:
        try:
            await repository.delete_index(
                EVIDENCE_INDEX, context=StorageOperationContext.system(tenant.tenant_id)
            )
        except HarborStorageError as error:
            failures.append(error)
    if failures:
        raise ExceptionGroup("canary collection cleanup failed", failures)


async def evidence_points(
    vectors: VectorIndexRepositoryPort, tenant_id: str
) -> list[VectorIndexRecord]:
    """Return every evidence point of the tenant, with its payload and vectors.

    Reads the tenant's evidence collection page by page as the system, past every access
    check, so a test can count or compare what is stored. On a recording client each page
    is a recorded ``scroll``.

    Args:
        vectors: The world's vector repository.
        tenant_id: The tenant whose collection to read.

    Returns:
        The points, in the order the store pages them.
    """
    context = StorageOperationContext.system(tenant_id)
    points: list[VectorIndexRecord] = []
    cursor: str | None = None
    while True:
        page = await vectors.scan_records(
            EVIDENCE_INDEX, limit=SCAN_PAGE, cursor=cursor, context=context
        )
        points.extend(page.records)
        cursor = page.next_cursor
        if cursor is None:
            return points
