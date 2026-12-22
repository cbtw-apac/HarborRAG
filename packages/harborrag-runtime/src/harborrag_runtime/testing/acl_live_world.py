"""The live canary world: the canary reset over a real database and a real Qdrant.

Test support only, and it ships in the wheel, so nothing outside ``testing`` imports it and
it never imports pytest. The reset writes every user, grant, key and document through the
admin service and the release sink, and every search runs the production retrieval engine
and the SQL permission reader. Each database URL carries a password: never log or print
one. A world opens its own engines and disposes of every one before it exits, so the
caller may drop the database right after.

Typical usage example:

    async with live_canary_world(CanaryEndpoints(owner_url, search_url, qdrant_url)) as world:
        report = await world.search("eng.user", "CANARY-TECH")
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
    create_access_engine,
)
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.schemas import ProjectRow, SourceRow
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclApiKeyRow,
    AclAuditLogRow,
    AclGrantRow,
    AclGroupMembershipRow,
    AclGroupRow,
    AclUserRow,
    TenantRow,
)
from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_FAILURES,
    DOCUMENT_VERSIONS,
    DOCUMENTS,
    PROJECTION_CLEANUP_JOBS,
    PROJECTION_MANIFESTS,
    SOURCE_SCOPES,
)
from harborrag_adapters.repositories.database.ingestion_control.summary_schema import (
    SUMMARY_SCOPES,
)
from harborrag_adapters.repositories.object_store import (
    ChunkArtifactReader,
    ImmutableArtifactReader,
    MemoryObjectStore,
)
from harborrag_adapters.repositories.vector.qdrant import QdrantDeployment, QdrantVectorRepository
from harborrag_core.base import utc_now
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.ports.canary import CanarySourceSink
from harborrag_core.schemas.ids import SourceId, TenantId
from harborrag_core.security.access_admin import AuditAction
from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    TENANT_A,
    CanaryCorpus,
    canary_documents,
)
from harborrag_core.security.grants import CallerAccess
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.graph_fakes import FakeKnowledgeGraphRepository
from harborrag_engine.ingestion import (
    EVIDENCE_INDEX,
    BM25SparseEncoder,
    VectorProjectionPolicy,
    VectorProjectionStore,
)
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupService
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.retrieval import RetrievalLane
from harborrag_engine.retrieval.service.contracts import (
    RetrievalOptions,
    RetrievalResources,
    RuntimeRetrievalReport,
)
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import (
    AccessAdminOptions,
    AccessAdminService,
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    CanaryResetResult,
    CanaryResetTools,
    DropReason,
    reset_canary_corpus,
)
from harborrag_engine.security.canary_reset import RESET_ENVIRONMENT
from harborrag_runtime.ingestion.maintenance.connection_removal import ConnectionRemovalService
from harborrag_runtime.retrieval.facades import KnowledgeFacade
from harborrag_runtime.testing.acl_release_sink import (
    ReleaseSinkServices,
    ReleaseSinkStores,
    ReleaseSourceSink,
)
from harborrag_runtime.testing.canary_retrieval import (
    CanaryRetrieval,
    RecordingTelemetry,
    canary_retrieval,
    canary_runtime,
    canary_vector_config,
    delete_canary_collections,
)
from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRuntime
from harborrag_runtime.testing.deterministic_embedder import (
    EMBEDDING_DIMENSIONS,
    DeterministicEmbedClient,
)
from harborrag_runtime.testing.release_doubles import (
    SPARSE_PROFILE,
    ParagraphTextParser,
    ReleaseStores,
    processing_profile,
    release_dependencies,
)

LOOKUP_TIMEOUT = timedelta(seconds=5)
"""Longest one permission lookup of the world may take, on either login."""
SCAN_PAGE = 256
"""Points read per page when the world counts or samples a tenant's points."""
_POOL_RECYCLE_SECONDS = 1800
_COUNTED_TABLES: Mapping[str, sa.FromClause] = MappingProxyType(
    {
        "tenants": TenantRow.__table__,
        "projects": ProjectRow.__table__,
        "sources": SourceRow.__table__,
        "source_scopes": SOURCE_SCOPES,
        "documents": DOCUMENTS,
        "document_versions": DOCUMENT_VERSIONS,
        "document_failures": DOCUMENT_FAILURES,
        "projection_manifests": PROJECTION_MANIFESTS,
        "projection_cleanup_jobs": PROJECTION_CLEANUP_JOBS,
        "summary_scopes": SUMMARY_SCOPES,
        "acl_users": AclUserRow.__table__,
        "acl_groups": AclGroupRow.__table__,
        "acl_group_memberships": AclGroupMembershipRow.__table__,
        "acl_grants": AclGrantRow.__table__,
        "acl_api_keys": AclApiKeyRow.__table__,
        "acl_audit_log": AclAuditLogRow.__table__,
    }
)
"""Every table the reset or the sink writes, by name, as ``row_counts`` reports them."""


@dataclass(frozen=True)
class CanaryEndpoints:
    """Where a live canary world keeps its data.

    Attributes:
        owner_url: Migrated control database, as the login that owns it; holds a password.
        search_url: The same database as the read-only search login; holds a password.
            On SQLite it is the owner's URL.
        qdrant_url: Qdrant server, or ``None`` for an embedded in-memory Qdrant.
    """

    owner_url: str = field(repr=False)
    search_url: str = field(repr=False)
    qdrant_url: str | None = None


@dataclass(frozen=True)
class LiveWorldOptions:
    """How a live canary world resets and caches.

    Attributes:
        cache_ttl: How long the access service reuses a loaded context.
        monotonic: Clock of the access cache, replaceable to expire it.
        clock: Wall clock of key expiry and change times, shared by both services.
        corpus: The definition the reset restores.
        operator: Who runs each reset, as its audit rows name it.
    """

    cache_ttl: timedelta = timedelta(seconds=2)
    monotonic: Callable[[], float] = time.monotonic
    clock: Callable[[], datetime] = utc_now
    corpus: CanaryCorpus = CANARY_CORPUS
    operator: str = "acl-world"


@dataclass(frozen=True)
class LiveWorldParts:
    """What a live canary world is built from.

    Attributes:
        tools: Admin service, access service and release sink the reset acts through.
        retrieval: The retrieval engine and its readers over the world's stores.
        embed: The one embedder of both the release path and the queries.
        parser: The release path's parser.
        graph: The one graph of the release path, the cleanup and the removal. Node keys
            carry the tenant or a tenant-scoped document ID, and scope IDs carry the source
            key, so both tenants share it.
        drops: Each mapping the retrieval passed to ``record_final_check_drops``.
        owner: Engine on the owner login, for the world's own counts.
        vectors: The Qdrant repository the sink writes and the retrieval reads.
        options: The options the world was opened with.
    """

    tools: CanaryResetTools
    retrieval: CanaryRetrieval
    embed: DeterministicEmbedClient
    parser: ParagraphTextParser
    graph: FakeKnowledgeGraphRepository
    drops: list[Mapping[DropReason, int]]
    owner: AsyncEngine
    vectors: QdrantVectorRepository
    options: LiveWorldOptions


class LiveCanaryWorld:
    """The canary corpus reset into real stores, with the tools to reset it again.

    Each reset's keys replace those of the tenants it reset, and the other tenants keep
    theirs, so a test that resets again reads with the keys that still work. Counts read
    the stores directly, never through access.

    Args:
        parts: The world's tools, retrieval, embedder and stores.
        reset: The reset that opened the world.
    """

    def __init__(self, parts: LiveWorldParts, reset: CanaryResetResult) -> None:
        self._parts = parts
        self._resets = [reset]
        self._keys = dict(reset.keys)
        self._admin_keys = dict(reset.admin_keys)

    @property
    def tools(self) -> CanaryResetTools:
        """The admin service, access service and sink every reset acts through."""
        return self._parts.tools

    @property
    def access(self) -> AccessService:
        """Access service on the search login; the retrieval's final check uses it too."""
        return self._parts.tools.access

    @property
    def admin(self) -> AccessAdminService:
        """Admin service on the owner login; a key it revokes leaves ``access`` at once."""
        return self._parts.tools.admin

    @property
    def sink(self) -> CanarySourceSink:
        """The release sink that writes projects, sources and documents."""
        return self._parts.tools.sink

    @property
    def retrieval(self) -> RuntimeRetrievalService:
        """Real retrieval engine over the world's Qdrant, control database and artifacts."""
        return self._parts.retrieval.retrieval

    @property
    def knowledge(self) -> KnowledgeFacade:
        """Real knowledge facade over ``retrieval``, for reads by ID."""
        return self._parts.retrieval.knowledge

    @property
    def embed(self) -> DeterministicEmbedClient:
        """The embedder of every document the sink released and every query."""
        return self._parts.embed

    @property
    def parser(self) -> ParagraphTextParser:
        """The release path's parser; its ``calls`` count every document read and parsed."""
        return self._parts.parser

    @property
    def graph(self) -> FakeKnowledgeGraphRepository:
        """The graph the release path writes and the cleanup and removal delete from."""
        return self._parts.graph

    @property
    def drops(self) -> list[Mapping[DropReason, int]]:
        """Each final-check drop count of a search, in search order."""
        return self._parts.drops

    @property
    def last_reset(self) -> CanaryResetResult:
        """The latest reset that finished: its keys, IDs and snapshot."""
        return self._resets[-1]

    @property
    def keys(self) -> Mapping[str, SecretStr]:
        """The raw key of each corpus key, from the last reset of its tenant."""
        return MappingProxyType(self._keys)

    @property
    def admin_keys(self) -> Mapping[TenantId, SecretStr]:
        """The raw key of each tenant's acting admin, from the last reset of that tenant."""
        return MappingProxyType(self._admin_keys)

    @property
    def acting_admin_key(self) -> SecretStr:
        """The raw key CANARY-TENANT-A's admin acts through since its last reset."""
        return self._admin_keys[TenantId(TENANT_A)]

    async def reset_again(self, *, tenants: Collection[str] | None = None) -> CanaryResetResult:
        """Run the canary reset again; its keys replace those of the tenants it reset.

        After a reset that fails part of the way, the keys of the tenants it reached no
        longer work; reset again.

        Args:
            tenants: Tenants to reset, or ``None`` for every corpus tenant.

        Returns:
            The new reset's keys, IDs and snapshot.

        Raises:
            CanaryResetRefusedError: The reset refused, wrote nothing and left the keys.
        """
        options = self._parts.options
        reset = await reset_canary_corpus(
            self.tools,
            environment=RESET_ENVIRONMENT,
            operator=options.operator,
            corpus=options.corpus,
            tenants=tenants,
        )
        self._resets.append(reset)
        self._keys.update(reset.keys)
        self._admin_keys.update(reset.admin_keys)
        return reset

    def reset_recorders(self) -> None:
        """Empty the recorders, as each test of a world shared by several tests needs.

        Empties ``drops``, ``embed.inputs`` and ``embed.requests`` in place, and sets
        ``parser.calls`` back to zero. The stores, the keys and the access service's cache
        stay as they are, so only tests that change none of them may share a world.
        """
        self._parts.drops.clear()
        self._parts.embed.inputs.clear()
        self._parts.embed.requests.clear()
        self._parts.parser.calls = 0

    async def caller(self, key_name: str) -> CallerAccess:
        """Return the caller behind a corpus key, from the last reset of its tenant.

        Args:
            key_name: Name of a corpus key, such as ``eng.user``.

        Returns:
            The key's caller, groups and grants, through the access cache.
        """
        return await self.access.context_for_key(self._keys[key_name].get_secret_value())

    async def search(
        self,
        key_name: str,
        query: str,
        *,
        narrowing: Narrowing = Narrowing(),
        top_k: int = 50,
        lane: RetrievalLane = RetrievalLane.HYBRID,
    ) -> RuntimeRetrievalReport:
        """Check a search request of a corpus key, then run it on the retrieval engine.

        Args:
            key_name: Name of the corpus key that searches.
            query: Question to search for.
            narrowing: Projects and sources the request names; empty names nothing.
            top_k: Passages to return, from 1 to 100.
            lane: Dense vectors, sparse terms, or both fused.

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
            options=RetrievalOptions(lane=lane),
            access=context,
        )

    def runtime(self, chat: FakeChatFacade) -> FakeRuntime:
        """Return a runtime handle whose retrieval and knowledge facades read this world.

        Args:
            chat: Chat model double of the runtime.

        Returns:
            A ``FakeRuntime`` over ``retrieval`` and ``knowledge``.
        """
        return canary_runtime(self.retrieval, self.knowledge, chat)

    async def point_count(self, tenant_id: str) -> int:
        """Return how many points the tenant's evidence collection holds."""
        return len(await self.points(tenant_id))

    async def sample_vector(self, tenant_id: str) -> tuple[str, tuple[float, ...]]:
        """Return the ID and dense vector of the tenant's point with the lowest ID."""
        point = min(await self.points(tenant_id), key=lambda record: record.id)
        return point.id, tuple(point.vector)

    async def audit_count(self, action: AuditAction | None = None) -> int:
        """Return how many audit rows hold ``action``, or all of them for ``None``."""
        statement = sa.select(sa.func.count()).select_from(AclAuditLogRow)
        if action is not None:
            statement = statement.where(AclAuditLogRow.action == action.value)
        async with self._parts.owner.connect() as connection:
            return int((await connection.execute(statement)).scalar_one())

    async def row_counts(self) -> Mapping[str, int]:
        """Return the row count of every table the reset writes, by table name."""
        counts = [
            sa.select(sa.func.count()).select_from(table).scalar_subquery().label(name)
            for name, table in _COUNTED_TABLES.items()
        ]
        async with self._parts.owner.connect() as connection:
            row = (await connection.execute(sa.select(*counts))).mappings().one()
        return MappingProxyType({name: int(count) for name, count in row.items()})

    async def add_extra_source(self, key: str) -> SourceId:
        """Create the corpus's extra source ``key`` and ingest it, granting nothing.

        Args:
            key: Key of one of the corpus's extra sources, such as ``extra``.

        Returns:
            The source's ID.

        Raises:
            KeyError: The corpus has no extra source with this key.
        """
        corpus = self._parts.options.corpus
        extra = next((source for source in corpus.extra_sources if source.key == key), None)
        if extra is None:
            raise KeyError(key)
        tenant_id = TenantId(corpus.project(extra.project_key).tenant_id)
        held = await self.sink.ensure_source(extra, tenant_id=tenant_id)
        await self.sink.ingest(held, canary_documents(extra), tenant_id=tenant_id)
        return held.source_id

    async def points(self, tenant_id: str) -> list[VectorIndexRecord]:
        """Return every evidence point of the tenant, with its payload and vectors."""
        context = StorageOperationContext.system(tenant_id)
        points: list[VectorIndexRecord] = []
        cursor: str | None = None
        while True:
            page = await self._parts.vectors.scan_records(
                EVIDENCE_INDEX, limit=SCAN_PAGE, cursor=cursor, context=context
            )
            points.extend(page.records)
            cursor = page.next_cursor
            if cursor is None:
                return points


@asynccontextmanager
async def live_canary_world(
    endpoints: CanaryEndpoints, *, options: LiveWorldOptions = LiveWorldOptions()
) -> AsyncIterator[LiveCanaryWorld]:
    """Open the world's stores, reset the corpus into them and yield the world.

    The control database must be migrated and hold no canary data the corpus does not
    name. Artifacts live in one in-memory object store and graph records in one in-memory
    graph, both shared by the sink and the retrieval. On a Qdrant server the collections
    live under a random namespace and are deleted on exit.

    Args:
        endpoints: The control database, its search login and the Qdrant.
        options: Cache, clocks, corpus and operator.

    Yields:
        LiveCanaryWorld: The world after its first reset.
    """
    async with AsyncExitStack() as stack:
        owner = create_control_plane_engine(endpoints.owner_url)
        stack.push_async_callback(owner.dispose)
        search = create_access_engine(endpoints.search_url, lookup_timeout=LOOKUP_TIMEOUT)
        stack.push_async_callback(search.dispose)
        control = _ingestion_control(endpoints.owner_url)
        await control.connect()
        stack.push_async_callback(control.close)
        config = canary_vector_config(endpoints.qdrant_url)
        vectors = QdrantVectorRepository(config)
        await vectors.connect()
        stack.push_async_callback(vectors.close)
        if config.deployment is QdrantDeployment.REMOTE:
            stack.push_async_callback(delete_canary_collections, vectors, options.corpus)
        parts = _parts(owner, search, control, vectors, options)
        reset = await reset_canary_corpus(
            parts.tools,
            environment=RESET_ENVIRONMENT,
            operator=options.operator,
            corpus=options.corpus,
        )
        yield LiveCanaryWorld(parts, reset)


def _ingestion_control(owner_url: str) -> IngestionControlPlaneDatabase:
    """Return the ingestion control plane on the owner login, over the migrated schema."""
    backend = "postgresql" if owner_url.startswith("postgresql") else "sqlite"
    client = SQLAlchemyDBClient(
        backend=backend,
        url=owner_url,
        pool_size=None,
        max_overflow=None,
        pool_recycle_seconds=_POOL_RECYCLE_SECONDS,
        echo=False,
    )
    return IngestionControlPlaneDatabase(client, create_schema=False)


def _parts(
    owner: AsyncEngine,
    search: AsyncEngine,
    control: IngestionControlPlaneDatabase,
    vectors: QdrantVectorRepository,
    options: LiveWorldOptions,
) -> LiveWorldParts:
    """Wire the services, the sink and the retrieval over the world's open stores."""
    access = AccessService(
        SqlPermissionReader(search, timeout=LOOKUP_TIMEOUT),
        AccessServiceOptions(environment=RESET_ENVIRONMENT, cache_ttl=options.cache_ttl),
        clock=options.clock,
        monotonic=options.monotonic,
    )
    sessions = create_session_factory(owner)
    grants = SqlAccessAdminStore(sessions)
    admin = AccessAdminService(
        SqlPermissionReader(owner, timeout=LOOKUP_TIMEOUT),
        grants,
        AccessAdminOptions(environment=RESET_ENVIRONMENT),
        forget_key=access.forget_key,
        clock=options.clock,
    )
    store = MemoryObjectStore()
    embed = DeterministicEmbedClient()
    parser = ParagraphTextParser()
    graph = FakeKnowledgeGraphRepository()
    release = DocumentReleaseService(
        release_dependencies(ReleaseStores(control, store, parser, embed, vectors, graph))
    )
    cleanup = ProjectionCleanupService(
        control=control,
        vector_store=VectorProjectionStore(
            vectors, VectorProjectionPolicy(dimension=EMBEDDING_DIMENSIONS)
        ),
        graph_store=graph,
    )
    sink = ReleaseSourceSink(
        ReleaseSinkStores(
            projects=SqlProjectRepository(sessions),
            connections=SqlConnectionRepository(sessions),
            ingestion=control,
            grants=grants,
            vectors=vectors,
        ),
        ReleaseSinkServices(
            release=release,
            removal=ConnectionRemovalService(control=control, cleanup=cleanup, graph=graph),
            cleanup=cleanup,
        ),
        processing=processing_profile(),
        corpus=options.corpus,
    )
    drops: list[Mapping[DropReason, int]] = []
    retrieval = canary_retrieval(
        RetrievalResources(
            embed_client=embed,
            vector_repository=vectors,
            active_versions=control.document_versions,
            chunk_reader=ChunkArtifactReader(ImmutableArtifactReader(store)),
            sparse_encoder=BM25SparseEncoder(SPARSE_PROFILE),
            access=access,
            document_snapshots=control.document_versions,
            source_catalog=control.source_scans,
        ),
        telemetry=RecordingTelemetry(drops),
    )
    return LiveWorldParts(
        tools=CanaryResetTools(admin=admin, access=access, sink=sink),
        retrieval=retrieval,
        embed=embed,
        parser=parser,
        graph=graph,
        drops=drops,
        owner=owner,
        vectors=vectors,
        options=options,
    )
