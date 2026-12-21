"""The control plane reads the labels stored on documents, in one statement."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.ingestion_control.document_versions import (
    DocumentVersionRepository,
)
from harborrag_core.schemas.ids import DocumentId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    CANARY_ISSUED_AT,
)

from .conftest import SQL_WORLD_BACKENDS, WorldBackend
from .sql_world import SqlCanaryWorld

pytestmark = [
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.parametrize("world_backend", SQL_WORLD_BACKENDS, indirect=True),
]

UNLABELLED = DocumentId("doc_unlabelled_0001")
UNKNOWN = DocumentId("doc_unknown_0001")


@dataclass(frozen=True)
class StoredDocuments:
    """The canary documents behind the control plane's document-version repository.

    Attributes:
        repository: The repository under test, on the owner's login.
        world: The seeded canary corpus, plus one unlabelled document.
        statements: Every SQL statement the repository's engine ran, in order.
    """

    repository: DocumentVersionRepository
    world: SqlCanaryWorld
    statements: list[str]


@pytest_asyncio.fixture
async def stored(world_backend: WorldBackend | None) -> AsyncIterator[StoredDocuments]:
    """Seed the canary corpus and one unlabelled document, and count the reader's SQL."""
    assert world_backend is not None
    url = world_backend.owner_url.render_as_string(hide_password=False)
    owner = create_control_plane_engine(url, poolclass=NullPool)
    try:
        world = await SqlCanaryWorld.seed_resources(
            owner, CANARY_CORPUS, issued_at=CANARY_ISSUED_AT
        )
        await world.add_unlabelled_document(UNLABELLED)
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
    statements: list[str] = []

    def record(*event_args: object) -> None:
        """Keep the SQL text of each statement the engine sends."""
        statements.append(str(event_args[2]))

    sa.event.listen(client.raw.sync_engine, "before_cursor_execute", record)
    try:
        yield StoredDocuments(DocumentVersionRepository(client), world, statements)
    finally:
        await client.close()


def _documents_statements(statements: list[str]) -> list[str]:
    """Return the statements that read the ``documents`` table."""
    return [statement for statement in statements if "documents" in statement]


async def test_document_labels_leaves_out_unlabelled_and_unknown(stored: StoredDocuments) -> None:
    """Labelled documents of both tenants come back; unlabelled and unknown ones do not.

    Mutants killed: the ``IS NOT NULL`` filters dropped, so an unlabelled row fails to
    build labels or reads as labelled; one statement per document instead of one in all.
    """
    labelled = [
        stored.world.document(source_key, CANARY_DOCUMENT_NAME)
        for source_key in ("employees", "arch", "tenantb")
    ]

    labels = await stored.repository.document_labels(
        [*(facts.document_id for facts in labelled), UNLABELLED, UNKNOWN]
    )

    assert labels == {facts.document_id: facts.labels for facts in labelled}
    reads = _documents_statements(stored.statements)
    assert len(reads) == 1
    assert reads[0].lstrip().upper().startswith("SELECT")


async def test_document_labels_of_no_ids_runs_no_statement(stored: StoredDocuments) -> None:
    """Asking for no documents answers at once, without a round trip.

    Mutant killed: the empty-input guard removed, which sends ``IN ()`` to the database.
    """
    assert await stored.repository.document_labels([]) == {}
    assert stored.statements == []
