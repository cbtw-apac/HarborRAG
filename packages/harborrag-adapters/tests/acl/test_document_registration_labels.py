"""Registering a document version writes the run's labels on its ``documents`` row."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import dataclass

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.ingestion_control.document_versions import (
    DocumentVersionRepository,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_VERSIONS,
    DOCUMENTS,
)
from harborrag_core.chunking import ConnectorType
from harborrag_core.contracts.errors import (
    LabelGap,
    MappingGap,
    SourceLabelsInvalidError,
    SourceMappingError,
)
from harborrag_core.ingestion import (
    AdmissionSnapshot,
    ChangeFingerprintBuilder,
    DocumentIdentityBuilder,
    DocumentVersionCandidate,
    DocumentVersionState,
    ProcessingProfile,
    SourceIdentity,
    identity_for_source,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)

from .conftest import SQL_WORLD_BACKENDS, SQLITE_WORLD, WorldBackend
from .sql_world import SqlCanaryWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

ON_BOTH_BACKENDS = pytest.mark.parametrize("world_backend", SQL_WORLD_BACKENDS, indirect=True)
ON_SQLITE = pytest.mark.parametrize("world_backend", [SQLITE_WORLD], indirect=True)
"""SQLite only, for the race its missing row lock allows; PostgreSQL locks the row."""

SOURCE = SourceIdentity(
    tenant_id=TENANT_A,
    connector_type=ConnectorType.LOCAL,
    connection_id="employees",
    source_item_id="notes/registration.md",
    source_scope_id="scope_registration",
)
DOCUMENT_ID = identity_for_source(SOURCE)
PHRASE_SOURCE = SOURCE.model_copy(
    update={"source_item_id": "notes/FOREIGN KEY constraint failed.md"}
)
"""A source item whose ID holds SQLite's foreign-key message, which PostgreSQL echoes."""
LEGACY_DOCUMENT_ID = "doc_legacy_registration"
"""Another document ID for ``PHRASE_SOURCE``, as a row stored under a legacy ID has."""
PROCESSING = ProcessingProfile(
    parser_profile="text-v1",
    normalizer_version="canonical-v1",
    chunk_strategy="route-evidence-v3",
    dense_encoder_profile="dense-v1",
    sparse_encoder_profile="bm25-v1",
    graph_projection_version="graph-v1",
)
EMPLOYEES = SourceLabels(TENANT_A, canary_project_id(PROJECT_A), canary_source_id("employees"))
RECRUITING = SourceLabels(TENANT_A, canary_project_id(PROJECT_A), canary_source_id("recruiting"))
EMPLOYEES_IN_ANOTHER_PROJECT = SourceLabels(
    TENANT_A, canary_project_id(PROJECT_INTERNAL), canary_source_id("employees")
)
TENANT_B_SOURCE = SourceLabels(TENANT_B, canary_project_id(PROJECT_B), canary_source_id("tenantb"))


@dataclass(frozen=True)
class Registry:
    """The document-version repository over a migrated database seeded with the canary sources.

    Attributes:
        repository: The repository under test, on the owner's login.
        client: The repository's database client, for reading rows back.
        url: URL of the database, for a second connection that races the repository.
    """

    repository: DocumentVersionRepository
    client: SQLAlchemyDBClient
    url: sa.URL

    async def add_legacy_row(self) -> None:
        """Store ``PHRASE_SOURCE`` under ``LEGACY_DOCUMENT_ID``, unlabelled."""
        async with self.client.sessions.begin() as session:
            await session.execute(
                sa.insert(DOCUMENTS).values(
                    document_id=LEGACY_DOCUMENT_ID,
                    tenant_id=PHRASE_SOURCE.tenant_id,
                    source_scope_id=PHRASE_SOURCE.source_scope_id,
                    connector_type=PHRASE_SOURCE.connector_type.value,
                    connection_id=PHRASE_SOURCE.connection_id,
                    source_item_id=PHRASE_SOURCE.source_item_id,
                    created_at=CANARY_ISSUED_AT,
                    updated_at=CANARY_ISSUED_AT,
                )
            )

    def fill_before_next_fill(self, labels: SourceLabels) -> None:
        """Make another SQLite connection fill the test document right before the next fill.

        It plays a concurrent registration that read the row after this one and wrote
        first, which SQLite allows because it takes no row lock.
        """
        fired: list[bool] = []
        database = self.url.database

        def fill_first(*event_args: object) -> None:
            """Commit ``labels`` on another connection before the repository's fill runs."""
            statement = str(event_args[2])
            if fired or not statement.startswith("UPDATE documents") or not database:
                return
            fired.append(True)
            with closing(sqlite3.connect(database)) as other:
                other.execute(
                    "UPDATE documents SET project_id = ?, source_id = ? WHERE document_id = ?",
                    (labels.project_id, labels.source_id, DOCUMENT_ID),
                )
                other.commit()

        sa.event.listen(self.client.raw.sync_engine, "before_cursor_execute", fill_first)

    async def labels(self) -> dict[str, SourceLabels]:
        """Return the labels stored on the test document, empty while it has none."""
        return await self.repository.document_labels([DOCUMENT_ID])

    async def row_counts(self) -> tuple[int, int]:
        """Return how many ``documents`` and ``document_versions`` rows the test document has."""
        async with self.client.sessions() as session:
            documents = await session.scalar(
                sa.select(sa.func.count())
                .select_from(DOCUMENTS)
                .where(DOCUMENTS.c.document_id == DOCUMENT_ID)
            )
            versions = await session.scalar(
                sa.select(sa.func.count())
                .select_from(DOCUMENT_VERSIONS)
                .where(DOCUMENT_VERSIONS.c.document_id == DOCUMENT_ID)
            )
        return int(documents or 0), int(versions or 0)


@pytest_asyncio.fixture
async def registry(world_backend: WorldBackend | None) -> AsyncIterator[Registry]:
    """Seed the canary tenants, projects and sources, and open the repository on them."""
    assert world_backend is not None
    url = world_backend.owner_url.render_as_string(hide_password=False)
    owner = create_control_plane_engine(url, poolclass=NullPool)
    try:
        await SqlCanaryWorld.seed_resources(owner, CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    finally:
        await owner.dispose()
    client = SQLAlchemyDBClient(
        backend=world_backend.owner_url.get_backend_name(),
        url=url,
        pool_size=None,
        max_overflow=None,
        pool_recycle_seconds=1800,
        echo=False,
    )
    await client.connect()
    try:
        yield Registry(DocumentVersionRepository(client), client, world_backend.owner_url)
    finally:
        await client.close()


def _candidate(
    content: str, labels: SourceLabels | None, *, source: SourceIdentity = SOURCE
) -> DocumentVersionCandidate:
    """Return the PENDING candidate of ``source``'s version holding ``content``."""
    fingerprints = ChangeFingerprintBuilder().build(
        admission=AdmissionSnapshot(source_version=content),
        canonical_evidence={"content": content},
        retrieval_metadata={"title": "Registration note"},
        processing=PROCESSING,
    )
    document_id = identity_for_source(source)
    return DocumentVersionCandidate(
        document_id=document_id,
        document_version_id=DocumentIdentityBuilder().document_version_id(
            document_id=document_id,
            canonical_content_hash=fingerprints.canonical_content_hash,
            retrieval_metadata_hash=fingerprints.retrieval_metadata_hash,
            processing_fingerprint=fingerprints.processing_fingerprint,
        ),
        source_identity=source,
        fingerprints=fingerprints,
        labels=labels,
    )


@ON_BOTH_BACKENDS
async def test_create_candidate_writes_labels_on_a_new_document(registry: Registry) -> None:
    """The first registration of a document stores the run's project and source on its row.

    Mutant killed: the ``documents`` insert leaves the label columns out, so the row is
    unlabelled.
    """
    state = await registry.repository.create_candidate(_candidate("first", EMPLOYEES))

    assert state == DocumentVersionState.PENDING
    assert await registry.labels() == {DOCUMENT_ID: EMPLOYEES}


@ON_BOTH_BACKENDS
@pytest.mark.parametrize("content", ["first", "second"], ids=["same-version", "new-version"])
async def test_create_candidate_fills_null_labels_of_an_existing_document(
    registry: Registry, content: str
) -> None:
    """A row written before labels existed gains them, whether the version is new or not.

    Mutants killed: the fill skipped, so the row stays unlabelled; the fill placed after
    the early return for a version already stored (``same-version``).
    """
    await registry.repository.create_candidate(_candidate("first", None))
    assert await registry.labels() == {}

    await registry.repository.create_candidate(_candidate(content, EMPLOYEES))

    assert await registry.labels() == {DOCUMENT_ID: EMPLOYEES}


@ON_BOTH_BACKENDS
async def test_create_candidate_with_other_labels_raises_document_mismatch(
    registry: Registry,
) -> None:
    """A document labelled with one source is never moved to another by a later version.

    Mutant killed: labels overwritten on mismatch, which would move the document between
    sources silently.
    """
    await registry.repository.create_candidate(_candidate("first", EMPLOYEES))

    with pytest.raises(SourceLabelsInvalidError) as raised:
        await registry.repository.create_candidate(_candidate("second", RECRUITING))

    assert raised.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert await registry.labels() == {DOCUMENT_ID: EMPLOYEES}
    assert await registry.row_counts() == (1, 1)


@ON_BOTH_BACKENDS
async def test_create_candidate_with_labels_of_another_tenant_raises_document_mismatch(
    registry: Registry,
) -> None:
    """Labels of another tenant than the document's source are refused before any write.

    Mutant killed: the tenant comparison removed, so the insert reaches the foreign key
    and answers ``source_mapping_invalid`` instead.
    """
    with pytest.raises(SourceLabelsInvalidError) as raised:
        await registry.repository.create_candidate(_candidate("first", TENANT_B_SOURCE))

    assert raised.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert await registry.row_counts() == (0, 0)


@ON_BOTH_BACKENDS
async def test_labels_naming_no_source_raise_source_mapping_invalid(registry: Registry) -> None:
    """Labels pairing a source with another project are refused by the labels foreign key.

    Mutant killed: the ``IntegrityError`` escapes, which classifies as a generic
    retryable code.
    """
    with pytest.raises(SourceMappingError) as raised:
        await registry.repository.create_candidate(
            _candidate("first", EMPLOYEES_IN_ANOTHER_PROJECT)
        )

    assert raised.value.gap is MappingGap.SOURCE_MISSING
    assert isinstance(raised.value.__cause__, IntegrityError)
    assert await registry.row_counts() == (0, 0)


@ON_BOTH_BACKENDS
async def test_filling_labels_that_name_no_source_raises_source_mapping_invalid(
    registry: Registry,
) -> None:
    """Filling an unlabelled row with labels that name no source is refused and changes nothing.

    Mutant killed: the ``IntegrityError`` of the fill escapes, which classifies as a
    generic retryable code.
    """
    await registry.repository.create_candidate(_candidate("first", None))

    with pytest.raises(SourceMappingError) as raised:
        await registry.repository.create_candidate(
            _candidate("second", EMPLOYEES_IN_ANOTHER_PROJECT)
        )

    assert raised.value.gap is MappingGap.SOURCE_MISSING
    assert isinstance(raised.value.__cause__, IntegrityError)
    assert await registry.labels() == {}
    assert await registry.row_counts() == (1, 1)


@ON_BOTH_BACKENDS
async def test_another_integrity_error_holding_the_sqlite_phrase_is_raised_unchanged(
    registry: Registry,
) -> None:
    """A labelled insert that breaks another constraint keeps its ``IntegrityError``.

    The source item is already stored under a legacy document ID, so the insert breaks
    ``uq_document_source_identity``. PostgreSQL echoes the item ID, which holds SQLite's
    foreign-key message, in the error text.

    Mutant killed: SQLite's message rule applied on every backend, which reports the
    PostgreSQL unique violation as a permanent ``source_mapping_invalid``.
    """
    await registry.add_legacy_row()

    with pytest.raises(IntegrityError):
        await registry.repository.create_candidate(
            _candidate("first", EMPLOYEES, source=PHRASE_SOURCE)
        )


@ON_SQLITE
async def test_a_fill_that_loses_to_other_labels_raises_document_mismatch(
    registry: Registry,
) -> None:
    """A fill that finds the row filled with other labels since it read it is refused.

    Mutant killed: the fill's row count unchecked, so the version is registered under
    a document labelled with another source.
    """
    await registry.repository.create_candidate(_candidate("first", None))
    registry.fill_before_next_fill(EMPLOYEES)

    with pytest.raises(SourceLabelsInvalidError) as raised:
        await registry.repository.create_candidate(_candidate("second", RECRUITING))

    assert raised.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert await registry.labels() == {DOCUMENT_ID: EMPLOYEES}
    assert await registry.row_counts() == (1, 1)


@ON_SQLITE
async def test_a_fill_that_loses_to_the_same_labels_is_accepted(registry: Registry) -> None:
    """A fill that finds the row filled with its own labels since it read it goes on.

    Mutant killed: a fill that changed no row treated as a mismatch, which refuses two
    concurrent registrations of the same run.
    """
    await registry.repository.create_candidate(_candidate("first", None))
    registry.fill_before_next_fill(EMPLOYEES)

    state = await registry.repository.create_candidate(_candidate("second", EMPLOYEES))

    assert state == DocumentVersionState.PENDING
    assert await registry.labels() == {DOCUMENT_ID: EMPLOYEES}
    assert await registry.row_counts() == (1, 2)
