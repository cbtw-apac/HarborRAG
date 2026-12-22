"""The source catalog lists only the sources a caller's access scope reaches.

One contract suite runs against the in-memory ``CorpusSourceCatalog`` (``unit``), the SQL
catalog on SQLite (``contract``) and the SQL catalog on PostgreSQL through the MCP login
(``integration``). Each key's scope comes from the access service, as an MCP call gets it.
The SQL-only tests pin ``scope_condition`` and the grouping of a scope by its labels.
"""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.reader_grants import (
    MCP_READER_LOGIN,
)
from harborrag_adapters.repositories.database.ingestion_control.access_scope import (
    scope_condition,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_VERSIONS,
    DOCUMENTS,
)
from harborrag_adapters.repositories.database.ingestion_control.source_scans import (
    SourceScanRepository,
)
from harborrag_core.ingestion import DocumentVersionState, ReadableSource, SourceCatalogQuery
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.access_rules import Action, in_scope
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    CanaryDocument,
    canary_document_id,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.context import AccessContext, AccessScope, ScopeCoverage
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.source_catalog_fakes import CorpusSourceCatalog
from harborrag_engine.retrieval.service.contracts import SourceCatalogReader
from harborrag_engine.security import AccessRequest, AccessService, AccessServiceOptions

from .conftest import SQL_WORLD_BACKENDS, LoginUrl, WorldBackend
from .sql_world import SqlCanaryWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

FAKE_CATALOG = pytest.param("fake", marks=pytest.mark.unit)
CATALOG_BACKENDS = [FAKE_CATALOG, *SQL_WORLD_BACKENDS]
"""The in-memory catalog, then the SQL catalog on SQLite and on PostgreSQL."""
ON_SQL = pytest.mark.parametrize("catalog_backend", SQL_WORLD_BACKENDS, indirect=True)
"""The SQL catalog only, for a test that writes rows or runs ``scope_condition``."""
KEY_ENVIRONMENT = "dev"
KEY_NAMES = [key.name for key in CANARY_CORPUS.keys]
PAGE_LIMIT = 21
"""The largest page the catalog serves, more than any corpus tenant's sources."""
HR_SOURCES = {
    (PROJECT_A, str(canary_source_id("employees"))),
    (PROJECT_A, str(canary_source_id("recruiting"))),
}
"""The project and source labels of hr.user's two granted sources."""
DOCUMENTS_PER_SOURCE = 3
"""Each corpus source holds its canary document and two notes."""
TENANT_A_SOURCES = sum(
    CANARY_CORPUS.project(source.project_key).tenant_id == TENANT_A
    for source in CANARY_CORPUS.sources
)
"""How many corpus sources the TENANT_A tenant holds."""
UNLABELLED_DOCUMENT_ID = "doc_unlabelled_published"
UNLABELLED_VERSION_ID = "ver_unlabelled_published_1"
UNLABELLED_SCOPE_ID = "scope_unlabelled_published"
SEEDED_AT = datetime(2026, 1, 2, tzinfo=UTC)


@dataclass(frozen=True)
class CatalogWorld:
    """The canary corpus behind one source catalog.

    Attributes:
        catalog: The catalog under test.
        owner: The owner's engine on the SQL catalog's database, or ``None`` for the fake.
    """

    catalog: SourceCatalogReader
    owner: AsyncEngine | None

    def sql_owner(self) -> AsyncEngine:
        """Return the owner's engine of a SQL world."""
        assert self.owner is not None, "the in-memory catalog has no database"
        return self.owner


@pytest_asyncio.fixture
async def mcp_login_url(acl_login_url: LoginUrl) -> sa.URL:
    """Return the MCP server's PostgreSQL login URL on the test database."""
    return await acl_login_url(MCP_READER_LOGIN)


@pytest.fixture(params=CATALOG_BACKENDS)
def catalog_backend(request: pytest.FixtureRequest, tmp_path: Path) -> WorldBackend | None:
    """Return the database of a SQL catalog, or ``None`` for the in-memory catalog.

    A sync fixture, so it requests the PostgreSQL fixtures only for the PostgreSQL
    parameter. They skip, or fail under CI, without a configured server.
    """
    match request.param:
        case "fake":
            return None
        case "sqlite":
            path = tmp_path / "control.db"
            shutil.copyfile(request.getfixturevalue("acl_sqlite_template"), path)
            url = sa.make_url(f"sqlite+aiosqlite:///{path}")
            return WorldBackend(owner_url=url, reader_url=url)
        case "postgres":
            return WorldBackend(
                owner_url=request.getfixturevalue("acl_postgres_url"),
                reader_url=request.getfixturevalue("mcp_login_url"),
            )
        case other:
            raise ValueError(f"unknown catalog backend {other!r}")


@pytest_asyncio.fixture
async def catalog(catalog_backend: WorldBackend | None) -> AsyncIterator[CatalogWorld]:
    """Yield the canary corpus behind the parametrized source catalog."""
    if catalog_backend is None:
        yield CatalogWorld(CorpusSourceCatalog(CANARY_CORPUS), owner=None)
        return
    owner = create_control_plane_engine(
        catalog_backend.owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        await SqlCanaryWorld.seed(
            owner, CANARY_CORPUS, environment=KEY_ENVIRONMENT, issued_at=CANARY_ISSUED_AT
        )
        client = SQLAlchemyDBClient(
            backend=catalog_backend.reader_url.get_backend_name(),
            url=catalog_backend.reader_url.render_as_string(hide_password=False),
            pool_size=None,
            max_overflow=None,
            pool_recycle_seconds=1800,
            echo=False,
        )
        await client.connect()
        try:
            yield CatalogWorld(SourceScanRepository(client), owner)
        finally:
            await client.close()
    finally:
        await owner.dispose()


async def _access_of(key_name: str) -> AccessContext:
    """Return the access a search by the canary key ``key_name`` gets from the access service."""
    store, keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, environment=KEY_ENVIRONMENT)
    service = AccessService(store, AccessServiceOptions(environment=KEY_ENVIRONMENT))
    caller = await service.context_for_key(keys[key_name])
    return await service.check_request(caller, AccessRequest(Action.SEARCH))


def _access(scope: AccessScope | None, tenant_id: str = TENANT_A) -> AccessContext:
    """Return the access of a caller in ``tenant_id`` whose scope is ``scope``."""
    return AccessContext(
        principal_id="user:usr_catalog", tenant_id=TenantId(tenant_id), scope=scope
    )


async def _listed(world: CatalogWorld, access: AccessContext) -> tuple[ReadableSource, ...]:
    """List every source ``access`` reaches in its own tenant, on one page."""
    return await world.catalog.list_readable_sources(
        SourceCatalogQuery(tenant_id=str(access.tenant_id), access=access, limit=PAGE_LIMIT)
    )


def _labels(source: ReadableSource) -> SourceLabels:
    """Return a listed source's labels, which every listed source carries."""
    assert source.labels is not None, source.source_scope_id
    return source.labels


def _label_pairs(sources: tuple[ReadableSource, ...]) -> set[tuple[str, str]]:
    """Return the project and source label of every listed source."""
    return {(_labels(source).project_id, _labels(source).source_id) for source in sources}


def _expected_sources(key_name: str) -> set[tuple[str, str]]:
    """Return the project and source labels of each source whose canary the key must find."""
    expected = {item.key_name: item for item in CANARY_CORPUS.expected}[key_name]
    return {
        (str(canary_project_id(source.project_key)), str(canary_source_id(source.key)))
        for source in CANARY_CORPUS.sources
        if source.canary in expected.must_find
    }


def _rows(sources: tuple[ReadableSource, ...]) -> list[tuple[str, SourceLabels | None, int]]:
    """Return the scope, labels and document count of each listed source, in order."""
    return [
        (source.source_scope_id, source.labels, source.active_document_count) for source in sources
    ]


def _source_labels(source_key: str) -> SourceLabels:
    """Return the labels every document of the canary source ``source_key`` carries."""
    source = CANARY_CORPUS.source(source_key)
    project = CANARY_CORPUS.project(source.project_key)
    return SourceLabels(
        project.tenant_id, str(canary_project_id(project.key)), str(canary_source_id(source.key))
    )


def _document_labels(document: CanaryDocument) -> SourceLabels:
    """Return the labels a canary document is stored with."""
    return _source_labels(document.source_key)


async def _selected_documents(owner: AsyncEngine, scope: AccessScope | None) -> set[str]:
    """Return the ID of every stored document ``scope_condition(scope)`` selects."""
    statement = sa.select(DOCUMENTS.c.document_id).where(scope_condition(scope, DOCUMENTS))
    async with owner.connect() as connection:
        return {str(value) for value in (await connection.scalars(statement)).all()}


async def _add_published_unlabelled_document(owner: AsyncEngine) -> None:
    """Store a TENANT_A document with an ACTIVE version and no project or source labels."""
    async with owner.begin() as connection:
        await connection.execute(
            sa.insert(DOCUMENTS).values(
                document_id=UNLABELLED_DOCUMENT_ID,
                tenant_id=TENANT_A,
                source_scope_id=UNLABELLED_SCOPE_ID,
                connector_type="localfile",
                connection_id="unlabelled",
                source_item_id=UNLABELLED_DOCUMENT_ID,
                active_document_version_id=UNLABELLED_VERSION_ID,
                created_at=SEEDED_AT,
                updated_at=SEEDED_AT,
            )
        )
        await connection.execute(
            sa.insert(DOCUMENT_VERSIONS).values(
                document_version_id=UNLABELLED_VERSION_ID,
                source_scope_id=UNLABELLED_SCOPE_ID,
                document_id=UNLABELLED_DOCUMENT_ID,
                canonical_content_hash="0" * 64,
                retrieval_metadata_hash="0" * 64,
                processing_fingerprint="unlabelled",
                admission_change_key="unlabelled",
                status=DocumentVersionState.ACTIVE.value,
                created_at=SEEDED_AT,
                updated_at=SEEDED_AT,
                activated_at=SEEDED_AT,
            )
        )


async def _move_documents(owner: AsyncEngine, source_key: str, source_scope_id: str) -> None:
    """Move every document of a canary source into another source scope, keeping its labels."""
    async with owner.begin() as connection:
        await connection.execute(
            sa.update(DOCUMENTS)
            .where(DOCUMENTS.c.source_id == str(canary_source_id(source_key)))
            .values(source_scope_id=source_scope_id)
        )


@pytest.mark.parametrize("key_name", KEY_NAMES)
async def test_each_key_lists_exactly_its_sources(catalog: CatalogWorld, key_name: str) -> None:
    """Each canary key lists exactly the sources whose canary it must find, once each.

    Kills: the permission-snapshot path kept, which lists nothing without snapshots, or the
    ``tenant_shared`` path kept, which lists every source of the tenant; and a catalog that
    ignores the scope.
    """
    access = await _access_of(key_name)

    listed = await _listed(catalog, access)

    assert _label_pairs(listed) == _expected_sources(key_name)
    assert len(listed) == len(_expected_sources(key_name))
    assert {_labels(source).tenant_id for source in listed} <= {str(access.tenant_id)}
    assert _expected_sources("hr.user") == HR_SOURCES


async def test_missing_scope_lists_nothing(catalog: CatalogWorld) -> None:
    """A caller without a scope lists no source, while a whole-tenant caller lists five.

    Kills: a missing scope read as the whole tenant.
    """
    nothing = await _listed(catalog, _access(None))
    everything = await _listed(catalog, _access(AccessScope.whole_tenant(TenantId(TENANT_A))))

    assert nothing == ()
    assert len(everything) == TENANT_A_SOURCES


async def test_counts_cover_only_active_documents(catalog: CatalogWorld) -> None:
    """hr.user's EMPLOYEES source counts its three published documents, not the superseded version.

    Kills: every version counted, which gives the EMPLOYEES source four documents.
    """
    listed = await _listed(catalog, await _access_of("hr.user"))

    counts = {_labels(source).source_id: source.active_document_count for source in listed}
    assert counts[str(canary_source_id("employees"))] == DOCUMENTS_PER_SOURCE


async def test_filters_and_cursor_select_like_the_adapter(catalog: CatalogWorld) -> None:
    """The scope, connector and cursor filters and the limit select the same rows everywhere.

    The listing is ordered by source scope, so a page after a cursor continues the full
    listing. A filter value taken from the listing selects exactly the matching rows.

    Kills: a cursor or connector filter dropped, in the SQL catalog or the fake.
    """
    access = _access(AccessScope.whole_tenant(TenantId(TENANT_A)))
    full = _rows(await _listed(catalog, access))
    tenant = str(access.tenant_id)

    first = await catalog.catalog.list_readable_sources(
        SourceCatalogQuery(tenant_id=tenant, access=access, limit=2)
    )
    second = await catalog.catalog.list_readable_sources(
        SourceCatalogQuery(
            tenant_id=tenant,
            access=access,
            after_source_scope_id=first[-1].source_scope_id,
            limit=2,
        )
    )
    by_scope = await catalog.catalog.list_readable_sources(
        SourceCatalogQuery(
            tenant_id=tenant,
            access=access,
            source_scope_ids=(full[1][0], full[3][0]),
            limit=PAGE_LIMIT,
        )
    )
    connector = first[0].connector_type
    by_connector = await catalog.catalog.list_readable_sources(
        SourceCatalogQuery(tenant_id=tenant, access=access, connector_types=(connector,))
    )
    other_connector = await catalog.catalog.list_readable_sources(
        SourceCatalogQuery(tenant_id=tenant, access=access, connector_types=("no-such-connector",))
    )

    assert [row[0] for row in full] == sorted(row[0] for row in full)
    assert _rows(first) == full[:2]
    assert _rows(second) == full[2:4]
    assert _rows(by_scope) == [full[1], full[3]]
    assert _rows(by_connector) == full
    assert other_connector == ()


SCOPE_CASES = {
    "nothing": AccessScope.nothing(TenantId(TENANT_A)),
    "none": None,
    "tenant": AccessScope.whole_tenant(TenantId(TENANT_A)),
    "partial_project": AccessScope(
        tenant_id=TenantId(TENANT_A),
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset({ProjectId(PROJECT_INTERNAL)}),
    ),
    "partial_source": AccessScope(
        tenant_id=TenantId(TENANT_A),
        coverage=ScopeCoverage.PARTIAL,
        source_ids=frozenset({SourceId(canary_source_id("employees"))}),
    ),
    "other_tenant": AccessScope(
        tenant_id=TenantId(TENANT_B),
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset({ProjectId(PROJECT_A)}),
    ),
}
"""Scopes ``scope_condition`` is checked on, by test ID."""
SELECTED_COUNTS = {
    "nothing": 0,
    "none": 0,
    "tenant": TENANT_A_SOURCES * DOCUMENTS_PER_SOURCE,
    "partial_project": DOCUMENTS_PER_SOURCE,
    "partial_source": DOCUMENTS_PER_SOURCE,
    "other_tenant": 0,
}
"""How many corpus documents each scope reaches."""


@ON_SQL
@pytest.mark.parametrize("case", list(SCOPE_CASES))
async def test_scope_condition_selects(catalog: CatalogWorld, case: str) -> None:
    """``scope_condition`` selects exactly the stored documents ``in_scope`` lets a caller read.

    Kills: an empty ``PARTIAL`` arm that widens to the tenant, such as a project-only scope
    that also matches every source (the ``[...] or None`` trap); a missing or empty scope
    read as the whole tenant; a ``PARTIAL`` arm without the tenant check, which lets a
    tenant B scope naming a TENANT_A project select TENANT_A documents.
    """
    scope = SCOPE_CASES[case]
    expected = {
        str(canary_document_id(document))
        for document in CANARY_CORPUS.documents
        if scope is not None and in_scope(scope, _document_labels(document))
    }

    selected = await _selected_documents(catalog.sql_owner(), scope)

    assert selected == expected
    assert len(selected) == SELECTED_COUNTS[case]


@ON_SQL
@pytest.mark.parametrize("key_name", ["acl.admin", "hr.user"], ids=["tenant", "partial"])
async def test_unlabelled_documents_are_never_listed(catalog: CatalogWorld, key_name: str) -> None:
    """A published document without labels changes no listing, whole-tenant or partial.

    The partial scope's project and source arms never match a NULL label, so the
    ``partial`` case pins the behaviour rather than a mutant.

    Kills: a ``TENANT`` arm without the label check, which lists the unlabelled
    document's scope as one more source.
    """
    access = await _access_of(key_name)
    before = _rows(await _listed(catalog, access))

    await _add_published_unlabelled_document(catalog.sql_owner())

    assert _rows(await _listed(catalog, access)) == before
    assert len(before) == len(_expected_sources(key_name))


@ON_SQL
async def test_pages_of_one_row_list_every_source_of_a_shared_scope(catalog: CatalogWorld) -> None:
    """Paging row by row lists what one page lists, when two sources share a scope.

    Kills: a cursor of the scope alone, which skips the scope's other rows when a page ends
    inside it.
    """
    owner = catalog.sql_owner()
    await _move_documents(owner, "recruiting", "scope-shared")
    await _move_documents(owner, "employees", "scope-shared")
    access = _access(AccessScope.whole_tenant(TenantId(TENANT_A)))
    full = await _listed(catalog, access)
    paged: list[ReadableSource] = []
    last: ReadableSource | None = None
    while len(paged) <= len(full):
        page = await catalog.catalog.list_readable_sources(
            SourceCatalogQuery(
                tenant_id=str(access.tenant_id),
                access=access,
                after_source_scope_id=last.source_scope_id if last else None,
                after_labels=(_labels(last).project_id, _labels(last).source_id) if last else None,
                limit=1,
            )
        )
        if not page:
            break
        (last,) = page
        paged.append(last)

    assert len({source.source_scope_id for source in full}) < len(full)
    assert tuple(paged) == full


@ON_SQL
async def test_each_listed_scope_carries_its_own_labels(catalog: CatalogWorld) -> None:
    """A source scope whose documents carry two label pairs is listed once per pair.

    The RECRUITING documents move into the EMPLOYEES source scope with their labels, so one scope then
    holds both sources' documents.

    Kills: a listing grouped by source scope only, with ``min()`` over the labels, which
    merges the two sources into one row under the EMPLOYEES labels with six documents.
    """
    access = await _access_of("acl.admin")
    employees_scope = next(
        source.source_scope_id
        for source in await _listed(catalog, access)
        if _labels(source).source_id == canary_source_id("employees")
    )

    await _move_documents(catalog.sql_owner(), "recruiting", employees_scope)

    shared = [row for row in _rows(await _listed(catalog, access)) if row[0] == employees_scope]
    assert len(shared) == 2
    assert set(shared) == {
        (employees_scope, _source_labels("employees"), DOCUMENTS_PER_SOURCE),
        (employees_scope, _source_labels("recruiting"), DOCUMENTS_PER_SOURCE),
    }
