"""Connection removal over a migrated SQLite database whose foreign keys are on."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.jobs import SqlJobRepository
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.schemas import SourceRow
from harborrag_adapters.repositories.database.ingestion_control.connection_records import (
    ConnectionRecordRepository,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENTS,
    SOURCE_SCOPES,
)
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.project import Project
from harborrag_core.ports.control_plane import JobRepositoryPort
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey
from harborrag_runtime.application.control_plane.connections import ConnectionService
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.testing.connection_fakes import (
    JIRA_WRITE,
    Runs,
    Submitter,
    fake_control_plane,
)

pytestmark = [pytest.mark.contract, pytest.mark.acl, pytest.mark.asyncio]

KEY = ConnectionKey(tenant_id=TENANT_A, project_id="demo", connection_id="demo-tickets")
DOCUMENT_ID = "doc_canary_0001"
SCOPE_ID = "scope_canary_0001"
SEEDED_AT = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)


class _PurgingRemoval:
    """Connection removal whose purge runs the real purge of the ingestion records.

    Vectors and the graph are not part of this test, so a removal without purge
    changes nothing.

    Args:
        records: The ingestion records of the test database.
    """

    def __init__(self, records: ConnectionRecordRepository) -> None:
        self._records = records

    async def remove(self, *, tenant_id: str, source_key: str, purge: bool = False) -> None:
        """Delete the connection's runs, documents and scopes when ``purge`` is set."""
        if purge:
            await self._records.purge(tenant_id=tenant_id, connection_id=source_key)


@dataclass(frozen=True)
class _SqlWorld:
    """A ``ConnectionService`` whose projects, connections and jobs live in SQLite.

    Attributes:
        service: The service under test.
        jobs: The SQL job repository the service records removals in.
        engine: Engine on the test database, with foreign keys on.
    """

    service: ConnectionService
    jobs: JobRepositoryPort
    engine: AsyncEngine


@pytest_asyncio.fixture
async def sql_world(tmp_path: Path) -> AsyncIterator[_SqlWorld]:
    """Yield the service over a migrated SQLite file holding project ``demo`` of TENANT_A."""
    dsn = f"sqlite+aiosqlite:///{tmp_path / 'control.db'}"
    run_migrations(dsn)
    engine = create_control_plane_engine(dsn)
    records = SQLAlchemyDBClient(
        backend="sqlite",
        url=dsn,
        pool_size=None,
        max_overflow=None,
        pool_recycle_seconds=300,
        echo=False,
    )
    await records.connect()
    sessions = create_session_factory(engine)
    jobs = SqlJobRepository(sessions)
    control_plane = replace(
        fake_control_plane([], FakeSecrets()),
        projects=SqlProjectRepository(sessions),
        connections=SqlConnectionRepository(sessions),
        jobs=jobs,
    )
    await control_plane.projects.create(
        Project(id=KEY.project_id, tenant_id=TENANT_A, name="DEMO", collection=KEY.project_id)
    )
    runs = Runs()
    removal = _PurgingRemoval(ConnectionRecordRepository(records))

    async def provide_runs() -> Runs:
        return runs

    service = ConnectionService(
        control_plane=lambda: control_plane,
        runs=provide_runs,
        ingestions=Submitter(runs),
        removal=lambda: removal,  # type: ignore[arg-type,return-value]  # the purge-only stand-in
        destination_policy=DestinationPolicy(),
        instance_id="test",
        settings=RuntimeSettings(),
    )
    try:
        yield _SqlWorld(service, jobs, engine)
    finally:
        await records.close()
        await engine.dispose()


async def _seed_labelled_document(engine: AsyncEngine, connection: Connection) -> None:
    """Store one source scope and one document labelled with the connection's source."""
    async with engine.begin() as transaction:
        await transaction.execute(
            SOURCE_SCOPES.insert().values(
                source_scope_id=SCOPE_ID,
                tenant_id=TENANT_A,
                connector_type=connection.source_type,
                connection_id=connection.source_key,
                configuration_fingerprint="fingerprint",
                created_at=SEEDED_AT,
                updated_at=SEEDED_AT,
            )
        )
        await transaction.execute(
            DOCUMENTS.insert().values(
                document_id=DOCUMENT_ID,
                tenant_id=TENANT_A,
                source_scope_id=SCOPE_ID,
                connector_type=connection.source_type,
                connection_id=connection.source_key,
                source_item_id="DEMO-1",
                created_at=SEEDED_AT,
                updated_at=SEEDED_AT,
                project_id=connection.project_id,
                source_id=connection.id,
            )
        )


async def _document_labels(engine: AsyncEngine) -> list[tuple[object, ...]]:
    """Return each stored document with its project and source labels."""
    statement = sa.select(DOCUMENTS.c.document_id, DOCUMENTS.c.project_id, DOCUMENTS.c.source_id)
    async with engine.connect() as connection:
        return [tuple(row) for row in await connection.execute(statement)]


async def _source_status(engine: AsyncEngine, source_id: str) -> str | None:
    """Return the status of the sources row, or None once it is gone."""
    statement = sa.select(SourceRow.status).where(SourceRow.id == source_id)
    async with engine.connect() as connection:
        return await connection.scalar(statement)


async def test_removal_keeps_labelled_documents_without_purge_and_drops_them_with_purge(
    sql_world: _SqlWorld,
) -> None:
    """Without purge the source row and its labelled document stay; a purge drops both.

    The document's label is a foreign key to the source row, so the row must stay
    without purge, and a purge must delete the documents before the row. Kills the
    mutants: the row still deleted without purge, which the key refuses so the job
    fails; and the row deleted before the documents on purge, which the key refuses
    so both stay.
    """
    service = sql_world.service
    await service.put(KEY, JIRA_WRITE, actor="u")
    stored = await service.stored(KEY)
    await _seed_labelled_document(sql_world.engine, stored)

    job_id = await service.delete(KEY, actor="u")
    await service.aclose()
    kept_job = await sql_world.jobs.get(job_id, tenant_ids=None)
    kept_labels = await _document_labels(sql_world.engine)
    kept_status = await _source_status(sql_world.engine, stored.id)
    claimed = await service.claim_removal(stored, job_id=job_id, purge=True)
    await service.finish_deletion(stored, job_id=job_id, purge=True)
    purged_job = await sql_world.jobs.get(job_id, tenant_ids=None)

    assert kept_job is not None and kept_job.status == "succeeded"
    assert kept_labels == [(DOCUMENT_ID, stored.project_id, stored.id)]
    assert kept_status == "deleted"
    assert claimed
    assert purged_job is not None and purged_job.status == "succeeded"
    assert await _document_labels(sql_world.engine) == []
    assert await _source_status(sql_world.engine, stored.id) is None
