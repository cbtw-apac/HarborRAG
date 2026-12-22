"""Every DocumentLabelReaderPort behaves as the port says: the fake and the SQL reader."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Protocol

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.schemas import ProjectRow, SourceRow
from harborrag_adapters.repositories.database.control_plane.schemas_access import TenantRow
from harborrag_adapters.repositories.database.ingestion_control.document_labels import (
    SqlDocumentLabelReader,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_VERSIONS,
    DOCUMENTS,
    PROJECTION_MANIFESTS,
    SOURCE_SCOPES,
)
from harborrag_adapters.repositories.database.ingestion_control.topology.policy_schema import (
    BUILD_DOCUMENTS,
)
from harborrag_adapters.repositories.database.ingestion_control.topology.schema import (
    TOPOLOGY_BUILDS,
    TOPOLOGY_JOBS,
)
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.labels import DocumentLabelReaderPort, UnmappedConnection
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    TENANT_A,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.testing.label_fakes import InMemoryDocumentLabels

from .conftest import WORLD_BACKENDS, WorldBackend
from .sql_world import BROKEN_STORE_DSN, CONNECTOR_TYPE, SEED_ACTOR

pytestmark = [
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.parametrize("world_backend", WORLD_BACKENDS, indirect=True),
]

PAGE_SIZE = 2
UNBOUNDED = 100


class LabelWorld(Protocol):
    """A store behind one ``DocumentLabelReaderPort``, with the controls that fill it."""

    @property
    def reader(self) -> DocumentLabelReaderPort:
        """The reader under test; read it again after ``break_store``."""
        ...

    async def add_source(self, connection_id: str, labels: SourceLabels) -> None:
        """Add the ``sources`` row that maps a connection to its labels."""
        ...

    async def add_scope(self, tenant_id: str, source_scope_id: str, *, connection_id: str) -> None:
        """Register a source scope of the connection."""
        ...

    async def add_document(
        self,
        tenant_id: str,
        document_id: str,
        *,
        connection_id: str,
        source_scope_id: str,
        labels: SourceLabels | None,
    ) -> None:
        """Add a document; ``labels=None`` stores NULL labels."""
        ...

    async def add_version(
        self,
        tenant_id: str,
        version_id: str,
        *,
        document_id: str,
        active: bool,
        evidence_points: int,
    ) -> None:
        """Add a version whose manifest lists ``evidence_points`` points."""
        ...

    async def add_build(
        self,
        tenant_id: str,
        build_id: str,
        *,
        document_id: str,
        input_document_ids: Sequence[str] = (),
    ) -> None:
        """Add a topology build of ``document_id``, which also takes the input documents."""
        ...

    async def labels_of(self, tenant_id: str, document_id: str) -> SourceLabels | None:
        """Return a document's labels, None while they are NULL."""
        ...

    async def break_store(self) -> None:
        """Make every later call fail as an unreachable store."""
        ...


class InMemoryLabelWorld:
    """``LabelWorld`` over ``InMemoryDocumentLabels``.

    Args:
        store: The fake, which is also the reader.
    """

    def __init__(self, store: InMemoryDocumentLabels) -> None:
        self._store = store

    @property
    def reader(self) -> DocumentLabelReaderPort:
        """The fake."""
        return self._store

    async def seed_owners(self) -> None:
        """Add the canary tenants, as the SQL world inserts their ``tenants`` rows."""
        for tenant in CANARY_CORPUS.tenants:
            self._store.add_tenant(tenant.tenant_id)

    async def add_source(self, connection_id: str, labels: SourceLabels) -> None:
        """Add the source row."""
        self._store.add_source(connection_id, labels)

    async def add_scope(self, tenant_id: str, source_scope_id: str, *, connection_id: str) -> None:
        """Register the scope in the fake."""
        self._store.add_scope(tenant_id, source_scope_id, connection_id=connection_id)

    async def add_document(
        self,
        tenant_id: str,
        document_id: str,
        *,
        connection_id: str,
        source_scope_id: str,
        labels: SourceLabels | None,
    ) -> None:
        """Add the document."""
        self._store.add_document(
            tenant_id,
            document_id,
            connection_id=connection_id,
            source_scope_id=source_scope_id,
            labels=labels,
        )

    async def add_version(
        self,
        tenant_id: str,
        version_id: str,
        *,
        document_id: str,
        active: bool,
        evidence_points: int,
    ) -> None:
        """Add the version."""
        self._store.add_version(
            tenant_id,
            version_id,
            document_id=document_id,
            active=active,
            evidence_point_ids=[f"{version_id}-point-{n}" for n in range(evidence_points)],
        )

    async def add_build(
        self,
        tenant_id: str,
        build_id: str,
        *,
        document_id: str,
        input_document_ids: Sequence[str] = (),
    ) -> None:
        """Add the build; the fake keeps no input documents, which it never reads."""
        del input_document_ids
        self._store.add_build(tenant_id, build_id, document_id=document_id)

    async def labels_of(self, tenant_id: str, document_id: str) -> SourceLabels | None:
        """Return the document's labels."""
        return self._store.labels_of(tenant_id, document_id)

    async def break_store(self) -> None:
        """Make every later call raise."""
        self._store.fail = True


def _client(url: str) -> SQLAlchemyDBClient:
    """Build a client of ``url`` that opens its engine on ``connect``."""
    return SQLAlchemyDBClient(
        backend=sa.make_url(url).get_backend_name(),
        url=url,
        pool_size=None,
        max_overflow=None,
        pool_recycle_seconds=1800,
        echo=False,
    )


class SqlLabelWorld:
    """``LabelWorld`` over a migrated database: seeded by the owner, read by the SQL reader.

    Args:
        owner: Engine that writes the seed rows.
        client: Connected client the reader runs on.
    """

    def __init__(self, owner: AsyncEngine, client: SQLAlchemyDBClient) -> None:
        self._owner = owner
        self._client = client
        self._reader = SqlDocumentLabelReader(client)

    @property
    def reader(self) -> SqlDocumentLabelReader:
        """The SQL reader."""
        return self._reader

    async def seed_owners(self) -> None:
        """Insert the canary tenants and projects that sources need."""
        async with self._owner.begin() as connection:
            await connection.execute(
                sa.insert(TenantRow),
                [
                    {"tenant_id": tenant.tenant_id, "created_at": CANARY_ISSUED_AT}
                    for tenant in CANARY_CORPUS.tenants
                ],
            )
            await connection.execute(
                sa.insert(ProjectRow),
                [
                    {
                        "id": canary_project_id(project.key),
                        "tenant_id": project.tenant_id,
                        "name": project.display_name,
                        "collection": f"collection_{project.key}",
                        "created_at": CANARY_ISSUED_AT,
                        "updated_at": CANARY_ISSUED_AT,
                    }
                    for project in CANARY_CORPUS.projects
                ],
            )

    async def add_source(self, connection_id: str, labels: SourceLabels) -> None:
        """Insert a ``sources`` row whose source key is the connection ID."""
        await self._insert(
            sa.insert(SourceRow).values(
                id=labels.source_id,
                tenant_id=labels.tenant_id,
                project_id=labels.project_id,
                connection_id=connection_id,
                source_key=connection_id,
                source_type=CONNECTOR_TYPE,
                name=connection_id,
                created_by=SEED_ACTOR,
                updated_by=SEED_ACTOR,
                created_at=CANARY_ISSUED_AT,
                updated_at=CANARY_ISSUED_AT,
            )
        )

    async def add_scope(self, tenant_id: str, source_scope_id: str, *, connection_id: str) -> None:
        """Insert a ``source_scopes`` row."""
        await self._insert(
            sa.insert(SOURCE_SCOPES).values(
                source_scope_id=source_scope_id,
                tenant_id=tenant_id,
                connector_type=CONNECTOR_TYPE,
                connection_id=connection_id,
                configuration_fingerprint=SEED_ACTOR,
                created_at=CANARY_ISSUED_AT,
                updated_at=CANARY_ISSUED_AT,
            )
        )

    async def add_document(
        self,
        tenant_id: str,
        document_id: str,
        *,
        connection_id: str,
        source_scope_id: str,
        labels: SourceLabels | None,
    ) -> None:
        """Insert a ``documents`` row."""
        await self._insert(
            sa.insert(DOCUMENTS).values(
                document_id=document_id,
                tenant_id=tenant_id,
                source_scope_id=source_scope_id,
                connector_type=CONNECTOR_TYPE,
                connection_id=connection_id,
                source_item_id=document_id,
                active_document_version_id=None,
                created_at=CANARY_ISSUED_AT,
                updated_at=CANARY_ISSUED_AT,
                project_id=None if labels is None else labels.project_id,
                source_id=None if labels is None else labels.source_id,
            )
        )

    async def add_version(
        self,
        tenant_id: str,
        version_id: str,
        *,
        document_id: str,
        active: bool,
        evidence_points: int,
    ) -> None:
        """Insert a version and its manifest; an active version is also named by its document."""
        del tenant_id
        async with self._owner.begin() as connection:
            await connection.execute(
                sa.insert(DOCUMENT_VERSIONS).values(
                    document_version_id=version_id,
                    source_scope_id="scope-version",
                    document_id=document_id,
                    canonical_content_hash=f"{1:064x}",
                    retrieval_metadata_hash=f"{1:064x}",
                    processing_fingerprint=SEED_ACTOR,
                    admission_change_key=SEED_ACTOR,
                    status="ACTIVE" if active else "RETIRED",
                    created_at=CANARY_ISSUED_AT,
                    updated_at=CANARY_ISSUED_AT,
                    activated_at=CANARY_ISSUED_AT,
                    retired_at=None if active else CANARY_ISSUED_AT,
                )
            )
            await connection.execute(
                sa.insert(PROJECTION_MANIFESTS).values(
                    document_version_id=version_id,
                    document_id=document_id,
                    manifest={
                        "document_id": document_id,
                        "document_version_id": version_id,
                        "evidence_point_ids": [
                            f"{version_id}-point-{n}" for n in range(evidence_points)
                        ],
                    },
                    created_at=CANARY_ISSUED_AT,
                    updated_at=CANARY_ISSUED_AT,
                )
            )
            if active:
                await connection.execute(
                    sa.update(DOCUMENTS)
                    .where(DOCUMENTS.c.document_id == document_id)
                    .values(active_document_version_id=version_id)
                )

    async def add_build(
        self,
        tenant_id: str,
        build_id: str,
        *,
        document_id: str,
        input_document_ids: Sequence[str] = (),
    ) -> None:
        """Insert a job of the document, its build, and the build's input document rows."""
        job_id = f"job-{build_id}"
        async with self._owner.begin() as connection:
            await connection.execute(
                sa.insert(TOPOLOGY_JOBS).values(
                    job_id=job_id,
                    tenant_id=tenant_id,
                    source_scope_id="scope-job",
                    document_id=document_id,
                    document_version_id="version-job",
                    policy_revision=1,
                    fingerprint="fingerprint",
                    policy={},
                    state="COMPLETED",
                    fence=1,
                    attempts=1,
                    created_at=CANARY_ISSUED_AT,
                )
            )
            await connection.execute(
                sa.insert(TOPOLOGY_BUILDS).values(
                    build_id=build_id,
                    tenant_id=tenant_id,
                    job_id=job_id,
                    fence=1,
                    verified=True,
                    manifest={},
                )
            )
            for input_id in (document_id, *input_document_ids):
                await connection.execute(
                    sa.insert(BUILD_DOCUMENTS).values(
                        tenant_id=tenant_id,
                        build_id=build_id,
                        document_id=input_id,
                        document_version_id="version-job",
                    )
                )

    async def labels_of(self, tenant_id: str, document_id: str) -> SourceLabels | None:
        """Read the document's labels, None while they are NULL."""
        statement = sa.select(DOCUMENTS.c.project_id, DOCUMENTS.c.source_id).where(
            DOCUMENTS.c.tenant_id == tenant_id, DOCUMENTS.c.document_id == document_id
        )
        async with self._owner.connect() as connection:
            project_id, source_id = (await connection.execute(statement)).one()
        if source_id is None:
            return None
        return SourceLabels(tenant_id, project_id, source_id)

    async def break_store(self) -> None:
        """Point the reader at a store that refuses every connection."""
        await self._client.close()
        self._client = _client(BROKEN_STORE_DSN)
        await self._client.connect()
        self._reader = SqlDocumentLabelReader(self._client)

    async def close(self) -> None:
        """Close the reader's client; the owner's engine belongs to the fixture."""
        await self._client.close()

    async def _insert(self, statement: sa.Executable) -> None:
        async with self._owner.begin() as connection:
            await connection.execute(statement)


@pytest_asyncio.fixture
async def label_reader(world_backend: WorldBackend | None) -> AsyncIterator[LabelWorld]:
    """Yield the store behind the parametrized reader: the fake, or SQLite or PostgreSQL."""
    if world_backend is None:
        fake = InMemoryLabelWorld(InMemoryDocumentLabels())
        await fake.seed_owners()
        yield fake
        return
    url = world_backend.owner_url.render_as_string(hide_password=False)
    owner = create_control_plane_engine(url, poolclass=NullPool)
    client = _client(url)
    await client.connect()
    world = SqlLabelWorld(owner, client)
    try:
        await world.seed_owners()
        yield world
    finally:
        await world.close()
        await owner.dispose()


def _labels(source_key: str) -> SourceLabels:
    """Return the labels of a canary source."""
    source = CANARY_CORPUS.source(source_key)
    project = CANARY_CORPUS.project(source.project_key)
    return SourceLabels(
        project.tenant_id, str(canary_project_id(project.key)), str(canary_source_id(source_key))
    )


async def _seed(world: LabelWorld) -> None:
    """Seed seven labelled documents in ``employees`` and ``tech``, one unmapped, one in tenant B.

    ``doc-employees-1`` has a retired and an active version, and ``build-tech-1`` lists a ``employees``
    document among its inputs.
    """
    for key in ("employees", "tech", "tenantb"):
        await world.add_source(key, _labels(key))
    for number in range(1, 5):
        await world.add_document(
            TENANT_A,
            f"doc-employees-{number}",
            connection_id="employees",
            source_scope_id="scope-employees-a" if number <= 2 else "scope-employees-b",
            labels=_labels("employees"),
        )
    for number in range(1, 4):
        await world.add_document(
            TENANT_A,
            f"doc-tech-{number}",
            connection_id="tech",
            source_scope_id="scope-tech",
            labels=_labels("tech"),
        )
    await world.add_document(
        TENANT_A, "doc-ghost-1", connection_id="ghost", source_scope_id="scope-ghost", labels=None
    )
    await world.add_document(
        TENANT_B,
        "doc-tenantb-1",
        connection_id="tenantb",
        source_scope_id="scope-tenantb",
        labels=_labels("tenantb"),
    )
    await world.add_version(
        TENANT_A, "ver-employees-1a", document_id="doc-employees-1", active=False, evidence_points=5
    )
    await world.add_version(
        TENANT_A, "ver-employees-1b", document_id="doc-employees-1", active=True, evidence_points=2
    )
    await world.add_version(
        TENANT_A, "ver-employees-2a", document_id="doc-employees-2", active=True, evidence_points=3
    )
    await world.add_version(
        TENANT_A, "ver-tech-1a", document_id="doc-tech-1", active=True, evidence_points=7
    )
    await world.add_version(
        TENANT_B, "ver-tb-1a", document_id="doc-tenantb-1", active=True, evidence_points=1
    )
    await world.add_build(TENANT_A, "build-employees-1", document_id="doc-employees-1")
    await world.add_build(
        TENANT_A, "build-tech-1", document_id="doc-tech-1", input_document_ids=["doc-employees-2"]
    )
    await world.add_build(TENANT_B, "build-tb-1", document_id="doc-tenantb-1")


async def test_summary_counts_documents_per_source_and_unmapped_per_connection(
    label_reader: LabelWorld,
) -> None:
    """Counts, scopes and unmapped connections are per source and per connection.

    Mutants killed: counting tenant B's documents; reading the unmapped group from the
    labelled rows, so the ``ghost`` connection vanishes.
    """
    await _seed(label_reader)

    summary = await label_reader.reader.summary(TENANT_A)

    assert summary.tenant_id == TENANT_A
    assert [(s.labels, s.documents, s.source_scope_ids) for s in summary.sources] == [
        (_labels("employees"), 4, ("scope-employees-a", "scope-employees-b")),
        (_labels("tech"), 3, ("scope-tech",)),
    ]
    assert summary.unmapped == (UnmappedConnection("ghost", 1),)


async def test_summary_lists_the_earlier_scopes_of_a_connection(label_reader: LabelWorld) -> None:
    """A scope no document names any more is listed with the source of its connection.

    Re-ingesting a connection with another query moves its documents to a new scope, while
    the graph keeps the old scope's records. Mutants killed: the scopes read from
    ``documents`` only, so those records never get labels and the tenant never passes the
    verify; and another connection's, tenant's or unmapped connection's scope listed.
    """
    await _seed(label_reader)
    await label_reader.add_scope(TENANT_A, "scope-employees-a", connection_id="employees")
    await label_reader.add_scope(TENANT_A, "scope-employees-earlier", connection_id="employees")
    await label_reader.add_scope(TENANT_A, "scope-ghost-earlier", connection_id="ghost")
    await label_reader.add_scope(TENANT_B, "scope-b-earlier", connection_id="tenantb")

    everything = await label_reader.reader.summary(TENANT_A)
    tech = await label_reader.reader.summary(TENANT_A, source_ids={_labels("tech").source_id})

    assert [s.source_scope_ids for s in everything.sources] == [
        ("scope-employees-a", "scope-employees-b", "scope-employees-earlier"),
        ("scope-tech",),
    ]
    assert [s.source_scope_ids for s in tech.sources] == [("scope-tech",)]


async def test_summary_filters_by_source_ids(label_reader: LabelWorld) -> None:
    """Only the named sources are counted; the unmapped documents stay listed.

    Mutant killed: the ``source_ids`` restriction ignored.
    """
    await _seed(label_reader)

    summary = await label_reader.reader.summary(TENANT_A, source_ids={_labels("tech").source_id})

    assert [s.labels for s in summary.sources] == [_labels("tech")]
    assert summary.unmapped == (UnmappedConnection("ghost", 1),)


async def test_page_walks_by_document_id_without_overlap_or_gap(label_reader: LabelWorld) -> None:
    """Pages of two cover the source once, in order, and the last page is empty.

    Mutant killed: ``>=`` in place of ``>`` on the cursor, which repeats a document and
    never reaches the empty page.
    """
    await _seed(label_reader)
    walked: list[str] = []
    after: str | None = None
    for _ in range(UNBOUNDED):
        page = await label_reader.reader.page(
            TENANT_A, _labels("employees").source_id, after=after, limit=PAGE_SIZE
        )
        if not page.document_ids:
            assert page.next_after is None
            break
        assert len(page.document_ids) <= PAGE_SIZE
        walked.extend(page.document_ids)
        after = page.next_after
        if len(walked) > UNBOUNDED:
            break

    assert walked == ["doc-employees-1", "doc-employees-2", "doc-employees-3", "doc-employees-4"]


async def test_page_gives_every_version_and_counts_only_active_manifests(
    label_reader: LabelWorld,
) -> None:
    """Retired versions are listed, but only active manifests add to the expected points.

    Mutants killed: versions limited to the active ones; evidence points summed over every
    manifest, which gives ten instead of five.
    """
    await _seed(label_reader)

    page = await label_reader.reader.page(
        TENANT_A, _labels("employees").source_id, after=None, limit=UNBOUNDED
    )

    assert page.version_ids == ("ver-employees-1a", "ver-employees-1b", "ver-employees-2a")
    assert page.active_version_ids == ("ver-employees-1b", "ver-employees-2a")
    assert page.expected_points == 5


async def test_page_gives_the_topology_builds_of_its_documents_only(
    label_reader: LabelWorld,
) -> None:
    """A build belongs to the document of its job, not to the documents it took as input.

    Mutant killed: builds selected through ``topology_build_documents``, which also lists a
    build's input documents, so ``build-tech-1`` shows up in the ``employees`` page.
    """
    await _seed(label_reader)

    employees = await label_reader.reader.page(
        TENANT_A, _labels("employees").source_id, after=None, limit=UNBOUNDED
    )
    tech = await label_reader.reader.page(
        TENANT_A, _labels("tech").source_id, after=None, limit=UNBOUNDED
    )

    assert employees.build_ids == ("build-employees-1",)
    assert tech.build_ids == ("build-tech-1",)


async def test_page_never_crosses_tenants(label_reader: LabelWorld) -> None:
    """A source ID read under another tenant finds nothing, and each tenant sees its own.

    Mutant killed: the ``tenant_id`` predicate dropped from the page or the summary, which
    shows ``employees``'s documents to tenant B.
    """
    await _seed(label_reader)
    reader = label_reader.reader

    foreign = await reader.page(
        TENANT_B, _labels("employees").source_id, after=None, limit=UNBOUNDED
    )
    own = await reader.page(TENANT_B, _labels("tenantb").source_id, after=None, limit=UNBOUNDED)
    summary = await reader.summary(TENANT_B)

    assert foreign.document_ids == ()
    assert foreign.build_ids == ()
    assert own.document_ids == ("doc-tenantb-1",)
    assert own.build_ids == ("build-tb-1",)
    assert own.expected_points == 1
    assert [s.labels for s in summary.sources] == [_labels("tenantb")]
    assert summary.unmapped == ()


async def test_tenant_exists_only_for_a_tenant_with_a_tenants_row(label_reader: LabelWorld) -> None:
    """A tenant exists when it has a ``tenants`` row, never because it has documents.

    Mutants killed: "unknown tenant passes verify" at the reader, which answers True for
    any tenant, so a mistyped ``--tenant`` verifies an empty tenant as passed; and the
    existence read from ``documents``, which lets a tenant with no ``tenants`` row through.
    """
    await _seed(label_reader)
    await label_reader.add_document(
        "CANARY-NO-ROW",
        "doc-no-row",
        connection_id="employees",
        source_scope_id="scope-x",
        labels=None,
    )
    reader = label_reader.reader

    assert await reader.tenant_exists(TENANT_A) is True
    assert await reader.tenant_exists(TENANT_B) is True
    assert await reader.tenant_exists("CANARY-TYPO") is False
    assert await reader.tenant_exists("CANARY-NO-ROW") is False


async def test_fill_missing_uses_tenant_and_source_key_and_is_idempotent(
    label_reader: LabelWorld,
) -> None:
    """A document takes the labels of the same tenant's source whose key is its connection.

    Mutant killed: the join on ``connection_id`` alone, which gives tenant B's document the
    labels of TENANT_A's ``employees`` source.
    """
    await _seed(label_reader)
    await label_reader.add_document(
        TENANT_A, "doc-fill-1", connection_id="employees", source_scope_id="scope-fill", labels=None
    )
    await label_reader.add_document(
        TENANT_B, "doc-fill-b", connection_id="employees", source_scope_id="scope-fill", labels=None
    )
    reader = label_reader.reader

    assert await reader.fill_missing(TENANT_B, limit=UNBOUNDED) == 0
    assert await label_reader.labels_of(TENANT_B, "doc-fill-b") is None
    assert await reader.fill_missing(TENANT_A, limit=UNBOUNDED) == 1
    assert await reader.fill_missing(TENANT_A, limit=UNBOUNDED) == 0

    assert await label_reader.labels_of(TENANT_A, "doc-fill-1") == _labels("employees")
    assert await label_reader.labels_of(TENANT_A, "doc-ghost-1") is None
    summary = await reader.summary(TENANT_A)
    assert summary.sources[0].documents == 5
    assert summary.unmapped == (UnmappedConnection("ghost", 1),)


async def test_fill_missing_labels_at_most_limit_documents(label_reader: LabelWorld) -> None:
    """One call labels no more than ``limit`` documents.

    Mutant killed: the ``LIMIT`` dropped from the selected documents.
    """
    await _seed(label_reader)
    for number in range(3):
        await label_reader.add_document(
            TENANT_A,
            f"doc-fill-{number}",
            connection_id="tech",
            source_scope_id="scope-fill",
            labels=None,
        )

    assert await label_reader.reader.fill_missing(TENANT_A, limit=2) == 2
    assert await label_reader.reader.fill_missing(TENANT_A, limit=2) == 1


async def test_reader_failure_raises_unavailable_not_empty(label_reader: LabelWorld) -> None:
    """A store that cannot answer raises from every method instead of returning an empty value.

    Mutant killed: a ``try`` that catches the failure and returns an empty summary or page
    or zero documents.
    """
    await _seed(label_reader)
    await label_reader.break_store()
    reader = label_reader.reader

    with pytest.raises(HarborUnavailableError):
        await reader.tenant_exists(TENANT_A)
    with pytest.raises(HarborUnavailableError):
        await reader.summary(TENANT_A)
    with pytest.raises(HarborUnavailableError):
        await reader.page(TENANT_A, _labels("employees").source_id, after=None, limit=PAGE_SIZE)
    with pytest.raises(HarborUnavailableError):
        await reader.fill_missing(TENANT_A, limit=PAGE_SIZE)
