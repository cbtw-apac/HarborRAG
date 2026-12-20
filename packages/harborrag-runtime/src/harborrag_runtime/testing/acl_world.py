"""The canary search world: the real retrieval engine over a real Qdrant and the canary corpus.

Test support only: nothing in production imports this module. Every vector read, access check
and final check runs production code. Only the embedding model, the permission store (unless
the world is opened over another one), the source catalog and the document version artifacts
are doubles, and the artifacts serve every version to any caller. People and documents are
synthetic.

Typical usage example:

    async with canary_search_world() as world:
        report = await world.search("eng.user", "CANARY-TECH")
"""

from __future__ import annotations

import secrets
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from hashlib import sha256

from harborrag_adapters.repositories.vector.qdrant import (
    QdrantDBClient,
    QdrantDeployment,
    QdrantVectorConfig,
    QdrantVectorRepository,
)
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
from harborrag_core.contracts.errors import StorageNotFoundError
from harborrag_core.indexing import VectorFilter, VectorIndexRecord
from harborrag_core.ingestion import (
    ActiveDocumentVersion,
    ArtifactReference,
    ChangeFingerprints,
    ChunkIndexEntry,
    ChunkSetArtifacts,
    ContentReference,
    DocumentIdentityBuilder,
    DocumentVersionSnapshot,
    DocumentVersionState,
    SparseEncoderProfile,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.models.embed import EmbeddingPurpose, HarborEmbedRequest
from harborrag_core.ports.access import PermissionReader
from harborrag_core.schemas.ids import ChunkId, DocumentId, TenantId
from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryCorpus,
    CanaryDocument,
    CanarySource,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_source_scope_id,
    canary_version_id,
)
from harborrag_core.security.grants import CallerAccess
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.source_catalog_fakes import CorpusSourceCatalog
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
from harborrag_engine.retrieval.service.document_catalog import DocumentCatalogReader
from harborrag_engine.retrieval.service.reader_resources import ReaderResources
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import (
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    DropReason,
)
from harborrag_engine.testing.retrieval_fakes import resources
from harborrag_runtime.retrieval.facades import KnowledgeFacade, RetrievalFacade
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
_ARTIFACT_BUCKET = "canary-artifacts"
_JSONL_MEDIA_TYPE = "application/x-ndjson"
_INDEX_MEDIA_TYPE = "application/json"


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


@dataclass(frozen=True, slots=True)
class _CanaryVersion:
    """One stored document version: its snapshot, its chunk artifacts and its one chunk."""

    snapshot: DocumentVersionSnapshot
    artifacts: ChunkSetArtifacts
    chunk: ChunkRecord


class CanaryArtifacts:
    """Active versions, snapshots and chunk artifacts of every version of the corpus documents.

    Each version holds one chunk, built from the same text as its point, and the last version
    of a document is its active one. Every version is served to any caller: nothing here
    hides a document from a caller who may not read it, so the access final check must.

    Args:
        corpus: Documents whose versions to hold.

    Attributes:
        calls: Number of calls of each method, by method name.
    """

    calls: Counter[str]

    def __init__(self, corpus: CanaryCorpus) -> None:
        self.calls = Counter()
        versions = [
            _canary_version(corpus, document, number, text)
            for document, number, text in _corpus_versions(corpus)
        ]
        self._by_key = {version.artifacts.chunks.key: version for version in versions}
        self._active = {
            version.snapshot.document_id: version
            for version in versions
            if version.snapshot.state is DocumentVersionState.ACTIVE
        }

    async def active_versions(
        self, document_ids: Sequence[str]
    ) -> dict[str, ActiveDocumentVersion]:
        """Return the active version of each named document the corpus holds."""
        self.calls["active_versions"] += 1
        return {
            document_id: ActiveDocumentVersion(
                document_id=version.snapshot.document_id,
                document_version_id=version.snapshot.document_version_id,
            )
            for document_id in document_ids
            if (version := self._active.get(DocumentId(document_id))) is not None
        }

    async def active_snapshot(self, document_id: str) -> DocumentVersionSnapshot | None:
        """Return the snapshot of a document's active version, or ``None`` for an unknown one."""
        self.calls["active_snapshot"] += 1
        version = self._active.get(DocumentId(document_id))
        return None if version is None else version.snapshot

    async def get_artifacts(
        self,
        chunks: ArtifactReference,
        index: ArtifactReference,
        *,
        context: StorageOperationContext,
    ) -> ChunkSetArtifacts:
        """Return the chunk artifacts stored under ``chunks`` and ``index``.

        Args:
            chunks: Reference of a version's chunk JSONL artifact.
            index: Reference of the same version's chunk index.
            context: Storage context of the read; any caller is served.

        Returns:
            The version's chunk artifacts and their one index entry.

        Raises:
            StorageNotFoundError: No version stores its chunks under both references.
        """
        del context
        self.calls["get_artifacts"] += 1
        version = self._version(chunks.key)
        if version.artifacts.index != index:
            raise StorageNotFoundError(f"no canary chunk index {index.key}")
        return version.artifacts

    async def get_chunk(
        self, artifacts: ChunkSetArtifacts, chunk_id: str, *, context: StorageOperationContext
    ) -> ChunkRecord:
        """Return the chunk ``chunk_id`` of ``artifacts``.

        Args:
            artifacts: Chunk artifacts of one version, as ``get_artifacts`` returns them.
            chunk_id: The chunk to read.
            context: Storage context of the read; any caller is served.

        Returns:
            The chunk.

        Raises:
            KeyError: The artifacts' index has no such chunk, as the object store adapter
                raises.
        """
        del context
        self.calls["get_chunk"] += 1
        artifacts.content_reference(chunk_id)
        return self._version(artifacts.chunks.key).chunk

    async def get_reference(
        self, reference: ContentReference, *, context: StorageOperationContext
    ) -> ChunkRecord:
        """Return the chunk stored at ``reference``.

        Args:
            reference: Byte range of one chunk in a version's chunk JSONL artifact.
            context: Storage context of the read; any caller is served.

        Returns:
            The chunk.

        Raises:
            StorageNotFoundError: No chunk is stored at that byte range.
        """
        del context
        self.calls["get_reference"] += 1
        version = self._version(reference.object_key)
        if version.artifacts.content_reference(str(version.chunk.chunk_id)) != reference:
            raise StorageNotFoundError(f"no canary chunk at {reference.object_key}")
        return version.chunk

    async def get_all(
        self,
        reference: ArtifactReference,
        *,
        context: StorageOperationContext,
        verify_integrity: bool = False,
    ) -> tuple[ChunkRecord, ...]:
        """Return every chunk stored under ``reference``: the version's one chunk."""
        del context, verify_integrity
        self.calls["get_all"] += 1
        return (self._version(reference.key).chunk,)

    def _version(self, key: str) -> _CanaryVersion:
        """Return the version whose chunks are stored under ``key``, or raise not found."""
        version = self._by_key.get(key)
        if version is None:
            raise StorageNotFoundError(f"no canary chunk artifact {key}")
        return version


@dataclass(frozen=True)
class CanaryPermissions:
    """The corpus in a permission store other than the world's own, with its raw keys.

    Attributes:
        reader: Permission store holding the corpus's tenants, grants, keys and documents.
        keys: Raw API key of each corpus key in ``reader``, by key name; left out of the repr.
    """

    reader: PermissionReader
    keys: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True)
class CanarySearchWorld:
    """The canary corpus loaded into Qdrant, its permission store and a real retrieval engine.

    Attributes:
        store: Permission store seeded from the corpus. The world reads it unless it was
            opened over other ``CanaryPermissions``, and then its controls and counts touch
            nothing the world reads.
        keys: Raw API key of each corpus key, by key name, in the store the world reads.
        access: Access service over the store the world reads; the retrieval engine's
            final check uses it too.
        retrieval: Real retrieval engine over the world's Qdrant, ``access`` and ``artifacts``.
        knowledge: Real knowledge facade over ``retrieval``, for evidence and document context
            reads by ID, and for the source listing over the corpus catalog.
        catalog: Real document metadata reader over the same Qdrant, ``access`` and
            ``artifacts``. No transport serves document metadata yet.
        artifacts: Snapshots and chunk artifacts of every corpus document version.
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
    knowledge: KnowledgeFacade
    catalog: DocumentCatalogReader
    artifacts: CanaryArtifacts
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
        """Return a runtime handle whose retrieval and knowledge facades read this world.

        Args:
            chat: Chat model double of the runtime.

        Returns:
            A ``FakeRuntime`` whose ``retrieval`` is a real ``RetrievalFacade`` over
            ``retrieval``, and whose ``knowledge`` is ``knowledge``.
        """
        return FakeRuntime(
            chat, RetrievalFacade(_RetrievalOwner(self.retrieval)), knowledge=self.knowledge
        )


@asynccontextmanager
async def canary_search_world(  # noqa: PLR0913 - each keyword picks one part of the world
    *,
    corpus: CanaryCorpus = CANARY_CORPUS,
    qdrant_url: str | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    over_fetch_factor: int = 3,
    drift: bool = False,
    permissions: CanaryPermissions | None = None,
) -> AsyncIterator[CanarySearchWorld]:
    """Load the corpus into one evidence collection per tenant and open the world on it.

    Every document version becomes one point: the active version holds the document's text,
    and each superseded one holds ``STALE_CPM_TOKEN``. On a server the collections live
    under a random namespace and are deleted on exit. The key check, the access check and
    the final check all read one permission store.

    Args:
        corpus: Tenants, grants, keys and documents to load.
        qdrant_url: Qdrant server to load into, or ``None`` for an embedded in-memory Qdrant.
        monotonic: Clock of the access service's cache, replaceable to expire it.
        over_fetch_factor: Hits the first search pass reads per wanted passage, from 1 to 10.
        drift: Also load a point labelled with the TECH source that names a CPM note.
        permissions: The same corpus in another permission store, such as PostgreSQL, for
            the world to read instead of its in-memory store; its keys replace the world's.

    Yields:
        CanarySearchWorld: The world, with no Qdrant call or query embedding recorded yet.
    """
    store, keys = InMemoryAccessStore.from_corpus(corpus, environment=KEY_ENVIRONMENT)
    reader: PermissionReader = store
    if permissions is not None:
        reader, keys = permissions.reader, permissions.keys
    access = AccessService(
        reader, AccessServiceOptions(environment=KEY_ENVIRONMENT), monotonic=monotonic
    )
    config = _vector_config(qdrant_url)
    raw_calls: list[dict[str, object]] = []
    drops: list[Mapping[DropReason, int]] = []
    repository = QdrantVectorRepository(config, client=_RecordingClient(config, raw_calls))
    encoder = BM25SparseEncoder(SPARSE_PROFILE)
    embed = DeterministicEmbedClient()
    artifacts = CanaryArtifacts(corpus)
    await repository.connect()
    try:
        await _load(repository, corpus, encoder, drift=drift)
        retrieval = RuntimeRetrievalService(
            resources=replace(
                resources(
                    embed=embed,
                    vectors=repository,
                    chunks=artifacts,
                    active_versions=artifacts,
                    access=access,
                ),
                sparse_encoder=encoder,
                document_snapshots=artifacts,
                source_catalog=CorpusSourceCatalog(corpus),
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
            knowledge=KnowledgeFacade(_RetrievalOwner(retrieval)),
            catalog=_document_catalog(repository, access, artifacts),
            artifacts=artifacts,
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


def canary_chunk_id(document: CanaryDocument, number: int) -> str:
    """Return the ID of the one chunk, and so of the one point, of version ``number``.

    Args:
        document: A corpus document.
        number: The version, counting from 1; the last one is the active version.

    Returns:
        The chunk ID the world's point and chunk artifact of that version carry.
    """
    return f"chk_canary_{document.source_key}_{document.name}_{number}"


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


def _corpus_versions(corpus: CanaryCorpus) -> Iterator[tuple[CanaryDocument, int, str]]:
    """Yield every version of every corpus document, oldest first, with its number and text."""
    for document in corpus.documents:
        active = _active_version_number(document)
        for number in range(1, active):
            yield document, number, _superseded_text(document, number)
        yield document, active, document.text


def _active_version_number(document: CanaryDocument) -> int:
    """Return the number of a document's active version: the one after its superseded ones."""
    return document.superseded_versions + 1


def _corpus_points(corpus: CanaryCorpus) -> list[_CanaryPoint]:
    """Return one point per version of every corpus document."""
    return [
        _point(corpus, document, number, text)
        for document, number, text in _corpus_versions(corpus)
    ]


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
        "chunk_id": canary_chunk_id(document, number),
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
        "citation_locator": {"uri": _citation_uri(source, document)},
        **labels.payload(),
    }
    return _CanaryPoint(TenantId(project.tenant_id), text, payload)


def _citation_uri(source: CanarySource, document: CanaryDocument) -> str:
    """Return the link every version of a document cites: the source's own, or a synthetic page."""
    if source.citation_uri is not None:
        return source.citation_uri
    return f"https://docs.example.test/{document.source_key}/{document.name}"


def _canary_version(
    corpus: CanaryCorpus, document: CanaryDocument, number: int, text: str
) -> _CanaryVersion:
    """Return version ``number`` of a document as stored artifacts holding one chunk of ``text``."""
    chunk = _chunk_record(corpus, document, number, text)
    encoded = chunk.model_dump_json().encode()
    version_id = chunk.document_version_id
    chunks = _artifact_reference(f"chunks/{version_id}.jsonl", encoded, _JSONL_MEDIA_TYPE)
    index = _artifact_reference(
        f"chunks/{version_id}.index.json", str(chunk.chunk_id).encode(), _INDEX_MEDIA_TYPE
    )
    entry = ChunkIndexEntry(chunk_id=str(chunk.chunk_id), byte_offset=0, byte_length=len(encoded))
    state = (
        DocumentVersionState.ACTIVE
        if number == _active_version_number(document)
        else DocumentVersionState.RETIRED
    )
    return _CanaryVersion(
        snapshot=DocumentVersionSnapshot(
            document_id=chunk.document_id,
            document_version_id=version_id,
            fingerprints=ChangeFingerprints(
                admission_change_key=chunk.content_hash,
                canonical_content_hash=chunk.content_hash,
                retrieval_metadata_hash=chunk.content_hash,
                processing_fingerprint=chunk.content_hash,
            ),
            state=state,
            chunk_artifact=chunks,
            chunk_index_artifact=index,
        ),
        artifacts=ChunkSetArtifacts(chunks=chunks, index=index, entries=(entry,)),
        chunk=chunk,
    )


def _chunk_record(
    corpus: CanaryCorpus, document: CanaryDocument, number: int, text: str
) -> ChunkRecord:
    """Return the one chunk of version ``number`` of a document, matching its point."""
    source = corpus.source(document.source_key)
    chunk_id = ChunkId(canary_chunk_id(document, number))
    version_id = canary_version_id(document, number)
    return ChunkRecord(
        strategy_version="canary-1",
        logical_chunk_id=ChunkId(f"logical:{chunk_id}"),
        chunk_id=chunk_id,
        connector_type=ConnectorType.LOCAL,
        document_kind=DocumentKind.LOCAL_FILE,
        record_kind=RecordKind.EVIDENCE,
        chunk_kind=ChunkKind.TEXT,
        tenant_id=TenantId(corpus.project(source.project_key).tenant_id),
        connection_id=f"{source.project_key}/{source.key}",
        source_scope_id=canary_source_scope_id(source.key),
        source_item_id=document.name,
        source_version=str(version_id),
        document_id=canary_document_id(document),
        document_version_id=version_id,
        ordinal=0,
        content=text,
        embedding_text=text,
        search_text=text,
        token_count=len(text.split()),
        content_hash=sha256(text.encode()).hexdigest(),
        citation_locator=CitationLocator(uri=_citation_uri(source, document)),
        hierarchy=ChunkHierarchy(document_title=document.name, section_path=(document.name,)),
        security=ChunkSecurity(permission_set_id="permission-set:canary"),
    )


def _artifact_reference(key: str, content: bytes, media_type: str) -> ArtifactReference:
    """Return the reference of an artifact holding ``content`` under ``key``."""
    return ArtifactReference(
        bucket=_ARTIFACT_BUCKET,
        key=key,
        sha256=sha256(content).hexdigest(),
        byte_size=len(content),
        media_type=media_type,
    )


def _document_catalog(
    repository: QdrantVectorRepository, access: AccessService, artifacts: CanaryArtifacts
) -> DocumentCatalogReader:
    """Return the document metadata reader over the world's Qdrant, access and artifacts."""
    return DocumentCatalogReader(
        ReaderResources(
            vectors=repository,
            access=access,
            topology=None,
            snapshots=artifacts,
            chunks=artifacts,
            sources=None,
            graph=None,
        )
    )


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
