"""The canary search world: the real retrieval engine over a real Qdrant and the canary corpus.

Test support only: nothing in production imports this module. Every vector read, access check
and final check runs production code. Only the embedding model, the permission store and the
readers a search never touches are doubles. People and documents are synthetic.

Typical usage example:

    async with canary_search_world() as world:
        report = await world.search("eng.user", "CANARY-TECH")
"""

from __future__ import annotations

import secrets
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from hashlib import sha256

from harborrag_adapters.repositories.vector.qdrant import (
    QdrantDBClient,
    QdrantDeployment,
    QdrantVectorConfig,
    QdrantVectorRepository,
)
from harborrag_core.chunking import ChunkKind, ConnectorType, RecordKind
from harborrag_core.indexing import VectorFilter, VectorIndexRecord
from harborrag_core.ingestion import DocumentIdentityBuilder, SparseEncoderProfile
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.models.embed import EmbeddingPurpose, HarborEmbedRequest
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryCorpus,
    CanaryDocument,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_version_id,
)
from harborrag_core.security.grants import CallerAccess
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.ingestion import (
    EVIDENCE_INDEX,
    BM25SparseEncoder,
    VectorProjectionPolicy,
    VectorProjectionStore,
)
from harborrag_engine.retrieval import RetrievalLane
from harborrag_engine.retrieval.service.contracts import (
    RetrievalOptions,
    RetrievalPolicy,
    RetrievalStep,
    RuntimeRetrievalReport,
)
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import (
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    DropReason,
)
from harborrag_engine.testing.retrieval_fakes import resources
from harborrag_runtime.retrieval.facades import RetrievalFacade
from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRuntime
from harborrag_runtime.testing.chat_service_double import FakeConnectionCatalog
from harborrag_runtime.testing.deterministic_embedder import DeterministicEmbedClient

STALE_CPM_TOKEN = "CANARY-CPM-SUPERSEDED"
"""Found only in version 1 of the CPM source's ``canary.md``, which version 2 superseded."""
DRIFT_TOKEN = "CANARY-DRIFT"
"""Found only in the drift point, which a world opened with ``drift=True`` holds."""

KEY_ENVIRONMENT = "dev"
"""Environment of the corpus keys, and so of the world's access service."""
EMBEDDING_DIMENSIONS = 3
"""Width of the deterministic embedder's vectors."""
SPARSE_PROFILE = SparseEncoderProfile(profile_id="bm25-v1")
"""Sparse encoder profile of both the loaded points and the queries."""

_DRIFT_SOURCE_KEY = "tech"
_DRIFT_DOCUMENT = ("cpm", "note-1.md")
_DRIFT_TEXT = (
    "Drift point stamped with the labels of the technical source while it names a note of "
    f"another source: {DRIFT_TOKEN}."
)
"""Text of the drift point, longer than any corpus text.

The deterministic embedder then ranks it last in the dense lane, so every other point keeps
its dense rank, and with it its fused score, whether the drift point is there or not.
"""
_RECORDED_CALLS = frozenset(
    {"query_points", "query_batch_points", "facet", "retrieve", "scroll", "count"}
)
"""Raw Qdrant calls that read points: searches, facets, reads by ID, scans and counts.

Recording every one keeps a new read path from bypassing ``raw_calls``.
"""


@dataclass(frozen=True, slots=True)
class _CanaryPoint:
    """One evidence point to load: its tenant, its text and its payload without vectors."""

    tenant_id: TenantId
    text: str
    payload: Mapping[str, object]


class _RecordingRaw:
    """A raw Qdrant client that records the keyword arguments of every call that reads points.

    Args:
        raw: The connected raw client.
        calls: List that receives each call's keyword arguments.
    """

    def __init__(self, raw: object, calls: list[dict[str, object]]) -> None:
        self._raw = raw
        self._calls = calls

    def __getattr__(self, name: str) -> object:
        """Return the raw client's attribute, recording the call when it is a search or facet."""
        attribute = getattr(self._raw, name)
        if name not in _RECORDED_CALLS:
            return attribute

        async def recorded(**kwargs: object) -> object:
            self._calls.append(dict(kwargs))
            return await attribute(**kwargs)

        return recorded


class _RecordingClient(QdrantDBClient):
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


class _RecordingTelemetry:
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
    """The owner a ``RetrievalFacade`` opens its retrieval service through.

    Args:
        service: The world's retrieval service.
    """

    def __init__(self, service: RuntimeRetrievalService) -> None:
        self._service = service

    async def _retrieval_service(self) -> RuntimeRetrievalService:
        """Return the world's retrieval service."""
        return self._service


@dataclass(frozen=True)
class CanarySearchWorld:
    """The canary corpus loaded into Qdrant, its permission store and a real retrieval engine.

    Attributes:
        store: Permission store seeded from the corpus.
        keys: Raw API key of each corpus key, by key name.
        access: Access service over ``store``; the retrieval engine's final check uses it too.
        retrieval: Real retrieval engine over the world's Qdrant and ``store``.
        raw_calls: Keyword arguments of every Qdrant call that reads points made since the
            world opened: ``query_points``, ``query_batch_points``, ``facet``, ``retrieve``,
            ``scroll`` and ``count``.
        drops: Each mapping the engine passed to ``record_final_check_drops``, one per search
            that got past the empty-scope short-circuit.
        embed_requests: Every query embedding request the engine made.
    """

    store: InMemoryAccessStore
    keys: Mapping[str, str]
    access: AccessService
    retrieval: RuntimeRetrievalService
    raw_calls: list[dict[str, object]]
    drops: list[Mapping[DropReason, int]]
    embed_requests: list[HarborEmbedRequest]

    async def caller(self, key_name: str) -> CallerAccess:
        """Return the caller behind a corpus key, as the key check of a request finds it.

        Args:
            key_name: Name of a corpus key, such as ``eng.user``.

        Returns:
            The key's caller, groups and grants.
        """
        return await self.access.context_for_key(self.keys[key_name])

    async def search(  # noqa: PLR0913 - mirrors the search request a transport sends
        self,
        key_name: str,
        query: str,
        *,
        narrowing: Narrowing = Narrowing(),
        top_k: int = 20,
        lane: RetrievalLane = RetrievalLane.HYBRID,
        filters: VectorFilter | None = None,
    ) -> RuntimeRetrievalReport:
        """Check a search request of a corpus key, then run it on the retrieval engine.

        Args:
            key_name: Name of the corpus key that searches.
            query: Question to search for.
            narrowing: Projects and sources the request names; empty names nothing.
            top_k: Passages to return, from 1 to 100.
            lane: Dense vectors, sparse terms, or both fused.
            filters: The caller's own payload conditions.

        Returns:
            The passages the key may read, with the search's diagnostics.

        Raises:
            HarborNotFoundError: The request names an item outside the key's grants.
        """
        caller = await self.caller(key_name)
        context = await self.access.check_request(
            caller, AccessRequest(Action.SEARCH, narrowing=narrowing)
        )
        return await self.retrieval.retrieve(
            query,
            tenant_id=str(context.tenant_id),
            top_k=top_k,
            options=RetrievalOptions(lane=lane, filters=filters),
            access=context,
        )

    def runtime(self, chat: FakeChatFacade) -> FakeRuntime:
        """Return a runtime handle whose retrieval facade searches this world.

        Args:
            chat: Chat model double of the runtime.

        Returns:
            A ``FakeRuntime`` whose ``retrieval`` is a real ``RetrievalFacade`` over
            ``retrieval``.
        """
        return FakeRuntime(chat, RetrievalFacade(_RetrievalOwner(self.retrieval)))


@asynccontextmanager
async def canary_search_world(
    *,
    corpus: CanaryCorpus = CANARY_CORPUS,
    qdrant_url: str | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    over_fetch_factor: int = 3,
    drift: bool = False,
) -> AsyncIterator[CanarySearchWorld]:
    """Load the corpus into one evidence collection per tenant and open the world on it.

    Every document version becomes one point: the active version holds the document's text,
    and each superseded one holds ``STALE_CPM_TOKEN``. On a server the collections live
    under a random namespace and are deleted on exit.

    Args:
        corpus: Tenants, grants, keys and documents to load.
        qdrant_url: Qdrant server to load into, or ``None`` for an embedded in-memory Qdrant.
        monotonic: Clock of the access service's cache, replaceable to expire it.
        over_fetch_factor: Hits the first search pass reads per wanted passage, from 1 to 10.
        drift: Also load a point labelled with the TECH source that names a CPM note.

    Yields:
        CanarySearchWorld: The world, with no Qdrant call or query embedding recorded yet.
    """
    store, keys = InMemoryAccessStore.from_corpus(corpus, environment=KEY_ENVIRONMENT)
    access = AccessService(
        store, AccessServiceOptions(environment=KEY_ENVIRONMENT), monotonic=monotonic
    )
    config = _vector_config(qdrant_url)
    raw_calls: list[dict[str, object]] = []
    drops: list[Mapping[DropReason, int]] = []
    repository = QdrantVectorRepository(config, client=_RecordingClient(config, raw_calls))
    encoder = BM25SparseEncoder(SPARSE_PROFILE)
    embed = DeterministicEmbedClient()
    await repository.connect()
    try:
        await _load(repository, corpus, encoder, drift=drift)
        retrieval = RuntimeRetrievalService(
            resources=replace(
                resources(embed=embed, vectors=repository, access=access),
                sparse_encoder=encoder,
            ),
            policy=RetrievalPolicy(
                embedding_model="canary-embed",
                embedding_dimensions=EMBEDDING_DIMENSIONS,
                over_fetch_factor=over_fetch_factor,
            ),
            telemetry=_RecordingTelemetry(drops),
        )
        raw_calls.clear()
        yield CanarySearchWorld(
            store=store,
            keys=keys,
            access=access,
            retrieval=retrieval,
            raw_calls=raw_calls,
            drops=drops,
            embed_requests=embed.requests,
        )
    finally:
        try:
            if config.deployment is QdrantDeployment.REMOTE:
                await _delete_collections(repository, corpus)
        finally:
            await repository.close()


def canary_source_scope_id(source_key: str) -> str:
    """Return the source scope every point of the canary source ``source_key`` carries."""
    return f"canary-{source_key}"


def canary_connection_catalog(corpus: CanaryCorpus = CANARY_CORPUS) -> FakeConnectionCatalog:
    """Return a connection catalog with one published connection per corpus source.

    The connection of a source is ``<project>/<source key>``. It holds that source and the
    one source scope its points carry.

    Args:
        corpus: Projects and sources to list.

    Returns:
        The catalog chat resolves a turn's connections with.
    """
    catalog = FakeConnectionCatalog()
    for source in corpus.sources:
        catalog.add(
            source.project_key,
            f"{source.project_key}/{source.key}",
            (canary_source_scope_id(source.key),),
            source_id=canary_source_id(source.key),
            documents=sum(document.source_key == source.key for document in corpus.documents),
        )
    return catalog


def _vector_config(qdrant_url: str | None) -> QdrantVectorConfig:
    """Return an embedded in-memory Qdrant, or the server under a random namespace."""
    if qdrant_url is None:
        return QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED)
    return QdrantVectorConfig(
        url=qdrant_url,
        prefer_grpc=False,
        namespace_prefix=f"acl_{secrets.token_hex(6)}",
    )


async def _load(
    repository: QdrantVectorRepository,
    corpus: CanaryCorpus,
    encoder: BM25SparseEncoder,
    *,
    drift: bool,
) -> None:
    """Provision each tenant's evidence collection and write its points."""
    points = [*_corpus_points(corpus), *(_drift_points(corpus) if drift else ())]
    embed = DeterministicEmbedClient()
    for tenant in corpus.tenants:
        context = StorageOperationContext.system(tenant.tenant_id)
        await VectorProjectionStore(
            repository, VectorProjectionPolicy(dimension=EMBEDDING_DIMENSIONS)
        ).provision(context=context)
        records = await _records(
            [point for point in points if point.tenant_id == tenant.tenant_id], embed, encoder
        )
        if records:
            await repository.upsert_records(EVIDENCE_INDEX, records, context=context)


async def _records(
    points: Sequence[_CanaryPoint],
    embed: DeterministicEmbedClient,
    encoder: BM25SparseEncoder,
) -> list[VectorIndexRecord]:
    """Embed the points' texts and return them as index records, in the given order.

    Each record's ID is the point ID production derives from the chunk ID, so the readers
    that look evidence up by ID find it.
    """
    if not points:
        return []
    response = await embed.aembed(
        request=HarborEmbedRequest(
            inputs=tuple(point.text for point in points), purpose=EmbeddingPurpose.DOCUMENT
        )
    )
    identity = DocumentIdentityBuilder()
    return [
        VectorIndexRecord(
            id=identity.point_id(chunk_id=str(point.payload["chunk_id"])),
            tenant_id=point.tenant_id,
            vector=list(embedding.value),
            sparse_vector=encoder.encode(point.text).vector,
            payload=dict(point.payload),
        )
        for point, embedding in zip(points, response.embeddings, strict=True)
    ]


def _corpus_points(corpus: CanaryCorpus) -> list[_CanaryPoint]:
    """Return one point per version of every corpus document."""
    points: list[_CanaryPoint] = []
    for document in corpus.documents:
        active = document.superseded_versions + 1
        points.extend(
            _point(corpus, document, number, _superseded_text(document, number))
            for number in range(1, active)
        )
        points.append(_point(corpus, document, active, document.text))
    return points


def _superseded_text(document: CanaryDocument, number: int) -> str:
    """Return the text of a superseded version: it holds ``STALE_CPM_TOKEN`` only."""
    return (
        f"Superseded version {number} of {document.name} of source {document.source_key}: "
        f"{STALE_CPM_TOKEN}."
    )


def _drift_points(corpus: CanaryCorpus) -> list[_CanaryPoint]:
    """Return the drift point: TECH labels on a CPM note's document ID and active version."""
    source_key, name = _DRIFT_DOCUMENT
    named = next(
        document
        for document in corpus.documents
        if document.source_key == source_key and document.name == name
    )
    labelled = replace(named, source_key=_DRIFT_SOURCE_KEY, name="drift.md")
    point = _point(corpus, labelled, 1, _DRIFT_TEXT)
    payload = {
        **point.payload,
        "document_id": str(canary_document_id(named)),
        "document_version_id": str(canary_version_id(named, named.superseded_versions + 1)),
    }
    return [replace(point, payload=payload)]


def _point(
    corpus: CanaryCorpus,
    document: CanaryDocument,
    number: int,
    text: str,
) -> _CanaryPoint:
    """Return version ``number`` of a document as one point holding ``text``."""
    source = corpus.source(document.source_key)
    project = corpus.project(source.project_key)
    labels = SourceLabels(
        project.tenant_id,
        str(canary_project_id(project.key)),
        str(canary_source_id(source.key)),
    )
    payload: dict[str, object] = {
        "chunk_id": f"chk_canary_{document.source_key}_{document.name}_{number}",
        "document_id": str(canary_document_id(document)),
        "document_version_id": str(canary_version_id(document, number)),
        "record_kind": RecordKind.EVIDENCE.value,
        "chunk_kind": [ChunkKind.TEXT.value],
        "connector_type": ConnectorType.LOCAL.value,
        "content": text,
        "content_hash": sha256(text.encode()).hexdigest(),
        "document_title": document.name,
        "section_path": [document.name],
        "source_scope_id": canary_source_scope_id(document.source_key),
        "source_item_id": document.name,
        "citation_locator": {
            "uri": f"https://docs.example.test/{document.source_key}/{document.name}"
        },
        **labels.payload(),
    }
    return _CanaryPoint(TenantId(project.tenant_id), text, payload)


async def _delete_collections(repository: QdrantVectorRepository, corpus: CanaryCorpus) -> None:
    """Delete every tenant's evidence collection, trying each one whatever the others do.

    A missing collection is skipped.

    Args:
        repository: The world's vector repository.
        corpus: Corpus whose tenants own the collections.

    Raises:
        ExceptionGroup: One or more deletes failed; each failure is in the group.
    """
    failures: list[Exception] = []
    for tenant in corpus.tenants:
        try:
            await repository.delete_index(
                EVIDENCE_INDEX, context=StorageOperationContext.system(tenant.tenant_id)
            )
        except Exception as error:  # noqa: BLE001 - every tenant is tried; failures are re-raised as a group
            failures.append(error)
    if failures:
        raise ExceptionGroup("canary collection cleanup failed", failures)
