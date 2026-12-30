"""The release sink writes the canary corpus into real stores and removes it again.

Each test opens a live canary world of its own, whose first reset already ran every write
through the sink: projects and connections in the control database, documents through the
real release path, points in Qdrant. The tests then read those stores directly.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
    IngestionReliabilityRepository,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import DOCUMENTS
from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborError,
    HarborInUseError,
    HarborNotFoundError,
    HarborUnavailableError,
    UnknownReferenceError,
)
from harborrag_core.domain.connection import Connection, default_source_key
from harborrag_core.ingestion import ProjectionManifest
from harborrag_core.ingestion.labels import LABEL_PROJECT_KEY, LABEL_SOURCE_KEY, LABEL_TENANT_KEY
from harborrag_core.ports.canary import SinkSource
from harborrag_core.schemas.ids import DocumentId, ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    CanaryDocument,
    CanaryProject,
    CanarySource,
    canary_source_scope_id,
)
from harborrag_core.security.context import AccessScope
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import VectorProjectionStore
from harborrag_engine.ingestion.maintenance.cleanup import (
    ProjectionCleanupBatch,
    ProjectionCleanupService,
)
from harborrag_runtime.ingestion.maintenance.connection_removal import (
    ConnectionRemovalIncompleteError,
)
from harborrag_runtime.testing.acl_live_world import (
    CanaryEndpoints,
    LiveCanaryWorld,
    live_canary_world,
)
from harborrag_runtime.testing.acl_release_sink import CANARY_SOURCE_TYPE

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

TENANT_A_ID = TenantId(TENANT_A)
DOCUMENTS_PER_SOURCE = 3
"""The canary document and two notes of every corpus source."""
FOREIGN_KEY = "foreign"
EXTRA_SCOPE = canary_source_scope_id("extra")
OUTSIDE_TENANTS = ("DEFAULT", "CANARY-NOPE")
"""A tenant without the test prefix, and a prefixed tenant the corpus does not name."""
STRAY = CanaryDocument("tech", "stray.md", "A note the corpus does not name: CANARY-STRAY.")
"""A document of the TECH source that is not in the corpus."""
CLAIM_TIMEOUT_SECONDS = 30
"""How long the removal waits for the paused worker's claim before the test fails."""


def _tenant(source: CanarySource) -> TenantId:
    """Return the tenant that holds a corpus source's project."""
    return TenantId(CANARY_CORPUS.project(source.project_key).tenant_id)


def _documents(source: CanarySource) -> list[CanaryDocument]:
    """Return the corpus documents of a source."""
    return [document for document in CANARY_CORPUS.documents if document.source_key == source.key]


async def _held(world: LiveCanaryWorld, tenant_id: TenantId, key: str) -> SinkSource:
    """Return the source with key ``key`` among the sink's sources of the tenant."""
    return next(
        source for source in await world.sink.sources(tenant_id) if source.source_key == key
    )


def _graph_scopes(world: LiveCanaryWorld) -> Counter[str]:
    """Return how many graph nodes and relations each source scope holds."""
    graph = world.graph
    return Counter(
        record.source_scope_id for record in (*graph.nodes.values(), *graph.relations.values())
    )


def _versioned_graph_scopes(world: LiveCanaryWorld) -> Counter[str]:
    """Return how many graph records of a document version each source scope holds.

    A record of no version, such as a source entity, stays until its scope is deleted, so a
    retired document's cleanup does not remove it.
    """
    graph = world.graph
    records = (*graph.nodes.values(), *graph.relations.values())
    return Counter(
        record.source_scope_id for record in records if record.document_version_id is not None
    )


async def _point_counts(world: LiveCanaryWorld) -> dict[str, int]:
    """Return the point count of each corpus tenant."""
    return {
        tenant.tenant_id: await world.point_count(tenant.tenant_id)
        for tenant in CANARY_CORPUS.tenants
    }


async def _document_ids(world: LiveCanaryWorld) -> frozenset[DocumentId]:
    """Return the documents that TENANT-A's points belong to."""
    return frozenset(
        DocumentId(str(point.payload["document_id"])) for point in await world.points(TENANT_A)
    )


def _fail_vector_cleanup_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the next vector cleanup raise, as an unreachable vector store would."""
    delete_manifest = VectorProjectionStore.delete_manifest
    failures = [HarborUnavailableError("vector store unreachable")]

    async def fail_once(
        store: VectorProjectionStore, manifest: object, *, context: StorageOperationContext
    ) -> None:
        if failures:
            raise failures.pop()
        await delete_manifest(store, manifest, context=context)

    monkeypatch.setattr(VectorProjectionStore, "delete_manifest", fail_once)


class _PausedCleanupWorker:
    """A second cleanup worker that claims a job while the removal drains, then pauses.

    On the removal's first cleanup pass it claims the first document's job and stops before
    reading that job's manifest. The removal must wait until this worker finishes.

    Args:
        monkeypatch: Patches the cleanup service and the manifest read for the test.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._claimed = asyncio.Event()
        self._resume = asyncio.Event()
        self._task: asyncio.Task[ProjectionCleanupBatch] | None = None
        run_documents = ProjectionCleanupService.run_documents
        projection_manifest = IngestionReliabilityRepository.projection_manifest

        async def paused_manifest(
            repository: IngestionReliabilityRepository, document_version_id: str
        ) -> ProjectionManifest | None:
            if not self._claimed.is_set():
                self._claimed.set()
                await self._resume.wait()
            return await projection_manifest(repository, document_version_id)

        async def claim_first(
            service: ProjectionCleanupService,
            *,
            tenant_id: str,
            document_ids: Sequence[str],
            limit: int = 100,
        ) -> ProjectionCleanupBatch:
            if self._task is None:
                first = run_documents(
                    service, tenant_id=tenant_id, document_ids=document_ids[:1], limit=1
                )
                self._task = asyncio.create_task(first)
                await asyncio.wait_for(self._claimed.wait(), CLAIM_TIMEOUT_SECONDS)
            return await run_documents(
                service, tenant_id=tenant_id, document_ids=document_ids, limit=limit
            )

        monkeypatch.setattr(IngestionReliabilityRepository, "projection_manifest", paused_manifest)
        monkeypatch.setattr(ProjectionCleanupService, "run_documents", claim_first)

    async def finish(self) -> ProjectionCleanupBatch:
        """Let the worker read the manifest and finish its job, and return its counts."""
        assert self._task is not None
        self._resume.set()
        return await self._task


@asynccontextmanager
async def _owner(endpoints: CanaryEndpoints) -> AsyncIterator[sa.ext.asyncio.AsyncEngine]:
    """Yield an engine of the test's own on the world's database, disposed afterwards."""
    engine = create_control_plane_engine(endpoints.owner_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@asynccontextmanager
async def _ingestion(endpoints: CanaryEndpoints) -> AsyncIterator[IngestionControlPlaneDatabase]:
    """Yield the ingestion control plane on the world's database, closed afterwards."""
    backend = "postgresql" if endpoints.owner_url.startswith("postgresql") else "sqlite"
    client = SQLAlchemyDBClient(
        backend=backend,
        url=endpoints.owner_url,
        pool_size=None,
        max_overflow=None,
        pool_recycle_seconds=1800,
        echo=False,
    )
    async with IngestionControlPlaneDatabase(client) as control:
        yield control


async def test_sink_publishes_each_document_with_its_labels(
    live_world: LiveCanaryWorld, live_endpoints: CanaryEndpoints
) -> None:
    """Each point and ``documents`` row is labelled with its tenant, project, source.

    Each source's connection also has its source scope and published documents, which is
    how connection chat and the document counts find it.

    Mutants killed: the release request planned without labels, so the first reset fails;
    the labels of the wrong source; no source scope registered, or one registered under the
    bare corpus key instead of ``<project>/<key>``.
    """
    reset = live_world.last_reset
    async with _owner(live_endpoints) as owner, owner.connect() as connection:
        rows = (await connection.execute(sa.select(DOCUMENTS))).mappings().all()
    async with _ingestion(live_endpoints) as control:
        for source in CANARY_CORPUS.sources:
            tenant_id = _tenant(source)
            project_id = reset.project_ids[source.project_key]
            source_id = reset.source_ids[source.key]
            connection_key = default_source_key(project_id, source.key)
            scope = canary_source_scope_id(source.key)
            records = control.connection_records
            documents = [row for row in rows if row["connection_id"] == connection_key]
            points = [
                point
                for point in await live_world.points(tenant_id)
                if point.payload.get("source_scope_id") == scope
            ]

            assert len(documents) == DOCUMENTS_PER_SOURCE, source.key
            assert {(row["project_id"], row["source_id"]) for row in documents} == {
                (project_id, source_id)
            }
            assert points, source.key
            assert {
                tuple(
                    point.payload[key]
                    for key in (LABEL_TENANT_KEY, LABEL_PROJECT_KEY, LABEL_SOURCE_KEY)
                )
                for point in points
            } == {(tenant_id, project_id, source_id)}
            scopes = await records.source_scope_ids_by_connection(
                tenant_id=tenant_id, connection_ids=[connection_key]
            )
            assert scopes == {connection_key: [scope]}
            assert await records.published_connection_ids(
                tenant_id=tenant_id, connection_ids=[connection_key]
            ) == {connection_key}


async def test_sink_replay_of_unchanged_documents_creates_no_version_and_no_embedding(
    live_world: LiveCanaryWorld,
) -> None:
    """Ingesting unchanged documents again adds no version, point or embedding.

    No document is even read again: an unchanged source version stops each release before
    its document is loaded and parsed.

    Mutant killed: every release forced to reprocess, which reads and parses every document
    again on each reset. Vectors are reused for unchanged chunks, so that mutant adds no
    version or embedding, and only the parser sees it.
    """
    versions = (await live_world.row_counts())["document_versions"]
    points = {
        tenant.tenant_id: await live_world.point_count(tenant.tenant_id)
        for tenant in CANARY_CORPUS.tenants
    }
    embedded = len(live_world.embed.inputs)
    parsed = live_world.parser.calls
    assert embedded > 0
    assert parsed > 0

    for source in CANARY_CORPUS.sources:
        held = await _held(live_world, _tenant(source), source.key)
        await live_world.sink.ingest(held, _documents(source), tenant_id=_tenant(source))

    assert (await live_world.row_counts())["document_versions"] == versions
    assert {tenant: await live_world.point_count(tenant) for tenant in points} == points
    assert len(live_world.embed.inputs) == embedded
    assert live_world.parser.calls == parsed


async def test_sink_remove_source_purges_its_points_and_rows(live_world: LiveCanaryWorld) -> None:
    """Removing an ungranted source takes away its points, rows, graph and connection.

    Every point count, every counted table and every graph scope is back where it was before
    the source was added. The counted tables include the projection manifests, cleanup jobs
    and summary scopes, which have no foreign key to the documents.

    Mutants killed: the connection removal run without a purge, which keeps the documents
    and the scope; the connection row left in place, so ``sources`` keeps listing it; the
    vector cleanup skipped, which leaves the points; the purge leaving manifests, cleanup
    jobs and summary scopes; the removal skipping ``delete_source_scope``, or wired to
    another graph, which leaves the source's graph records.
    """
    rows = await live_world.row_counts()
    points = await live_world.point_count(TENANT_A)
    graph = _graph_scopes(live_world)
    await live_world.add_extra_source("extra")
    assert await live_world.point_count(TENANT_A) > points
    assert _graph_scopes(live_world)[EXTRA_SCOPE] > 0

    await live_world.sink.remove_source(
        await _held(live_world, TENANT_A_ID, "extra"), tenant_id=TENANT_A_ID
    )

    assert await live_world.point_count(TENANT_A) == points
    assert await live_world.row_counts() == rows
    assert _graph_scopes(live_world) == graph
    assert "extra" not in {
        source.source_key for source in await live_world.sink.sources(TENANT_A_ID)
    }


async def test_removed_documents_are_no_longer_readable_by_a_tenant_wide_reader(
    live_world: LiveCanaryWorld,
) -> None:
    """A purged source's documents, and one its source dropped, stop being readable.

    A stored answer that cites one of them is kept back by this lookup. The stray document
    leaves the TECH source and keeps a row without an ACTIVE version, and the extra source is
    purged with its rows. Every other document stays readable.

    Mutant killed: a removal that leaves its documents an ACTIVE version, which shows every
    old answer about them to a reader of the whole tenant.
    """
    scope = AccessScope.whole_tenant(TENANT_A_ID)
    tech = await _held(live_world, TENANT_A_ID, "tech")
    documents = _documents(CANARY_CORPUS.source("tech"))
    kept = await _document_ids(live_world)
    await live_world.add_extra_source("extra")
    await live_world.sink.ingest(tech, [*documents, STRAY], tenant_id=TENANT_A_ID)
    every = await _document_ids(live_world)
    assert await live_world.access.readable_documents(scope, every) == every > kept

    await live_world.sink.ingest(tech, documents, tenant_id=TENANT_A_ID)
    await live_world.sink.remove_source(
        await _held(live_world, TENANT_A_ID, "extra"), tenant_id=TENANT_A_ID
    )

    assert await live_world.access.readable_documents(scope, every) == kept


async def test_sink_retried_removal_runs_the_failed_cleanup_and_leaves_no_point(
    live_world: LiveCanaryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal whose vector cleanup failed once is finished by the next removal.

    The first removal raises and keeps the connection. The second runs the failed cleanup
    before it purges, so no point, row or graph record of the source is left.

    Mutant killed: a retried removal that runs the cleanup only for documents it retires
    itself, which purges the rows of the already retired documents and leaves their points.
    """
    rows = await live_world.row_counts()
    points = await live_world.point_count(TENANT_A)
    graph = _graph_scopes(live_world)
    await live_world.add_extra_source("extra")
    _fail_vector_cleanup_once(monkeypatch)
    with pytest.raises(ConnectionRemovalIncompleteError):
        await live_world.sink.remove_source(
            await _held(live_world, TENANT_A_ID, "extra"), tenant_id=TENANT_A_ID
        )
    assert "extra" in {source.source_key for source in await live_world.sink.sources(TENANT_A_ID)}

    await live_world.sink.remove_source(
        await _held(live_world, TENANT_A_ID, "extra"), tenant_id=TENANT_A_ID
    )

    assert await live_world.point_count(TENANT_A) == points
    assert await live_world.row_counts() == rows
    assert _graph_scopes(live_world) == graph


@pytest.mark.parametrize("fails", [False, True], ids=["completed", "failed"])
async def test_purge_waits_for_claimed_cleanup_and_retries_its_failure(
    live_world: LiveCanaryWorld, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Preserve a claimed job's document until its points can be deleted, even on retry."""
    rows = await live_world.row_counts()
    points = await live_world.point_count(TENANT_A)
    await live_world.add_extra_source("extra")
    source = await _held(live_world, TENANT_A_ID, "extra")
    worker = _PausedCleanupWorker(monkeypatch)
    try:
        with pytest.raises(ConnectionRemovalIncompleteError):
            await live_world.sink.remove_source(source, tenant_id=TENANT_A_ID)
        assert await _held(live_world, TENANT_A_ID, "extra") == source
        assert await live_world.point_count(TENANT_A) > points
        if fails:
            _fail_vector_cleanup_once(monkeypatch)
    finally:
        batch = await worker.finish()

    assert batch.failed == int(fails)
    assert batch.completed == int(not fails)
    await live_world.sink.remove_source(source, tenant_id=TENANT_A_ID)
    assert await live_world.point_count(TENANT_A) == points
    assert await live_world.row_counts() == rows


async def test_sink_ingest_runs_the_cleanup_a_failed_ingest_left_for_a_stray_document(
    live_world: LiveCanaryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ingest whose stray-document cleanup failed is finished by the next ingest.

    The first ingest without the stray retires it and raises when its vector cleanup fails.
    The next ingest finds the stray already retired and still runs its failed cleanup, so
    the point count and the versioned graph records are back where they were.

    Mutant killed: ``ingest`` running the cleanup only for documents it retires itself,
    which never runs the failed job again and keeps the stray's points through every reset.
    """
    points = await live_world.point_count(TENANT_A)
    graph = _versioned_graph_scopes(live_world)
    tech = await _held(live_world, TENANT_A_ID, "tech")
    documents = _documents(CANARY_CORPUS.source("tech"))
    await live_world.sink.ingest(tech, [*documents, STRAY], tenant_id=TENANT_A_ID)
    assert await live_world.point_count(TENANT_A) > points
    _fail_vector_cleanup_once(monkeypatch)

    with pytest.raises(HarborError) as failed:
        await live_world.sink.ingest(tech, documents, tenant_id=TENANT_A_ID)
    await live_world.sink.ingest(tech, documents, tenant_id=TENANT_A_ID)

    assert str(failed.value) == "canary source tech could not clean a retired document"
    assert await live_world.point_count(TENANT_A) == points
    assert _versioned_graph_scopes(live_world) == graph


async def test_sink_refuses_every_call_for_a_tenant_outside_the_corpus(
    live_world: LiveCanaryWorld,
) -> None:
    """Every sink method refuses a tenant outside the corpus, changing nothing.

    The guard comes before any read or write, so a direct caller cannot purge or fill a
    real tenant's connection through the sink.

    Mutant killed: the sink's test-tenant guard removed, which lets ``remove_source`` purge
    a ``DEFAULT`` connection and ``ingest`` write into it.
    """
    rows = await live_world.row_counts()
    points = await _point_counts(live_world)
    employees = await _held(live_world, TENANT_A_ID, "employees")
    for tenant in OUTSIDE_TENANTS:
        tenant_id = TenantId(tenant)
        calls = (
            live_world.sink.sources(tenant_id),
            live_world.sink.ensure_project(CanaryProject(PROJECT_A, "Project A", tenant)),
            live_world.sink.ensure_source(CANARY_CORPUS.source("employees"), tenant_id=tenant_id),
            live_world.sink.remove_source(employees, tenant_id=tenant_id),
            live_world.sink.ingest(
                employees, _documents(CANARY_CORPUS.source("employees")), tenant_id=tenant_id
            ),
        )
        for call in calls:
            with pytest.raises(CanaryResetRefusedError) as refused:
                await call
            assert refused.value.reason is CanaryRefusal.NOT_A_TEST_TENANT

    assert await live_world.row_counts() == rows
    assert await _point_counts(live_world) == points


async def test_a_second_world_on_a_reset_database_refuses_documents_it_does_not_hold(
    live_world: LiveCanaryWorld, live_endpoints: CanaryEndpoints
) -> None:
    """A world opened on a database another world reset fails, naming the first source.

    Its own Qdrant is empty, so every kept version is missing its points there. The sink
    checks the points after each source, so the reset cannot report success with nothing
    searchable.

    Mutant killed: the sink's check of active documents and their points skipped, which
    lets the second world open with no point at all and every search empty.
    """
    assert await live_world.point_count(TENANT_A) > 0

    with pytest.raises(HarborError, match=r"^canary source employees has documents with no points"):
        async with live_canary_world(live_endpoints):
            pass


async def test_sink_refuses_to_remove_a_source_a_grant_names(live_world: LiveCanaryWorld) -> None:
    """A source that a grant names is refused as in use, and nothing of it is removed.

    Mutant killed: the grant check dropped, which purges the EMPLOYEES documents and points
    before the grant's foreign key stops the connection delete.
    """
    rows = await live_world.row_counts()
    points = await live_world.point_count(TENANT_A)
    employees = await _held(live_world, TENANT_A_ID, "employees")

    with pytest.raises(HarborInUseError) as refused:
        await live_world.sink.remove_source(employees, tenant_id=TENANT_A_ID)

    assert refused.value.details["grant_ids"]
    assert await live_world.row_counts() == rows
    assert await live_world.point_count(TENANT_A) == points


async def test_sink_lists_every_source_the_tenant_holds(
    live_world: LiveCanaryWorld, live_endpoints: CanaryEndpoints
) -> None:
    """``sources`` lists each corpus source and a connection the corpus does not name.

    Mutant killed: ``sources`` keeping only the corpus's sources, which hides a foreign
    source from the reset's guard.
    """
    async with _owner(live_endpoints) as owner:
        await SqlConnectionRepository(create_session_factory(owner)).put(
            Connection(
                id="src_someone_else",
                tenant_id=TENANT_A,
                project_id=PROJECT_INTERNAL,
                connection_id=FOREIGN_KEY,
                source_key=default_source_key(PROJECT_INTERNAL, FOREIGN_KEY),
                source_type=CANARY_SOURCE_TYPE,
                name=FOREIGN_KEY,
            ),
            create_only=True,
        )

    held = {source.source_key: source for source in await live_world.sink.sources(TENANT_A_ID)}

    expected = {source.key for source in CANARY_CORPUS.sources if _tenant(source) == TENANT_A_ID}
    assert set(held) == expected | {FOREIGN_KEY}
    assert held[FOREIGN_KEY] == SinkSource(
        FOREIGN_KEY, ProjectId(PROJECT_INTERNAL), SourceId("src_someone_else")
    )


async def test_sink_refuses_a_source_of_a_project_the_tenant_lacks(
    live_world: LiveCanaryWorld,
) -> None:
    """A source of a project the tenant lacks is refused; an unknown one is not found.

    The world adds only the corpus's own extra sources.

    Mutant killed: the project check dropped, which lets the store's foreign key fail
    instead with an error the reset cannot name.
    """
    stray = CanarySource("stray", "no-such-project", "CANARY-STRAY")
    unknown = SinkSource("stray", ProjectId(PROJECT_INTERNAL), SourceId("src_stray"))

    with pytest.raises(UnknownReferenceError):
        await live_world.sink.ensure_source(stray, tenant_id=TENANT_A_ID)
    with pytest.raises(HarborNotFoundError):
        await live_world.sink.remove_source(unknown, tenant_id=TENANT_A_ID)
    with pytest.raises(HarborNotFoundError):
        await live_world.sink.ingest(unknown, [], tenant_id=TENANT_A_ID)
    with pytest.raises(KeyError):
        await live_world.add_extra_source("stray")


async def test_sink_ingest_raises_naming_the_source_when_nothing_is_published(
    live_world: LiveCanaryWorld,
) -> None:
    """A document the release neither publishes nor keeps fails, naming the source.

    Its name and text stay out of the message.

    Mutant killed: the release outcome ignored, so a document that was never published
    passes as ingested.
    """
    tech = await _held(live_world, TENANT_A_ID, "tech")
    blank = CanaryDocument("tech", "blank.md", "   ")

    with pytest.raises(HarborError) as failed:
        await live_world.sink.ingest(tech, [blank], tenant_id=TENANT_A_ID)

    assert str(failed.value) == "canary source tech was not published"
    assert "blank.md" not in str(failed.value)
