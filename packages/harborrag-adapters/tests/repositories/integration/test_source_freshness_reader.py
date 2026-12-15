"""The SQL source freshness reader against a migrated SQLite control database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    INGESTION_TASKS,
    SOURCE_SCOPES,
)
from harborrag_adapters.repositories.database.ingestion_control.source_freshness import (
    SqlSourceFreshnessReader,
)
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.domain.connection import Connection, ConnectionStatus
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import IngestionTaskState
from harborrag_core.ports.source_freshness import UNKNOWN_CONNECTOR_TYPE, SourceFreshness

pytestmark = pytest.mark.contract

NOW = datetime(2026, 11, 21, 9, 0, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class _Run:
    task_id: str
    tenant_id: str
    scope: str
    status: IngestionTaskState
    submitted_minute: int
    completed_minute: int | None = None


@pytest_asyncio.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """A migrated SQLite control database."""
    dsn = f"sqlite+aiosqlite:///{tmp_path}/control.db"
    run_migrations(dsn)
    engine = create_control_plane_engine(dsn)
    yield engine
    await engine.dispose()


async def _add_scope(  # noqa: PLR0913 - the scope's own columns
    engine: AsyncEngine,
    tenant_id: str,
    scope: str,
    connector_type: str,
    *,
    connection_id: str | None = None,
    registered_minute: int = 0,
) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            SOURCE_SCOPES.insert(),
            {
                "source_scope_id": scope,
                "tenant_id": tenant_id,
                "connector_type": connector_type,
                "connection_id": connection_id or f"connection-{scope}",
                "configuration_fingerprint": "fingerprint",
                "created_at": NOW + timedelta(minutes=registered_minute),
                "updated_at": NOW,
            },
        )


async def _add_runs(engine: AsyncEngine, *runs: _Run) -> None:
    rows = [
        {
            "task_id": run.task_id,
            "tenant_id": run.tenant_id,
            "source_scope_id": run.scope,
            "status": run.status.value,
            "submitted_at": NOW + timedelta(minutes=run.submitted_minute),
            "completed_at": (
                None
                if run.completed_minute is None
                else NOW + timedelta(minutes=run.completed_minute)
            ),
            "request": {},
            "summary": {},
        }
        for run in runs
    ]
    async with engine.begin() as connection:
        await connection.execute(INGESTION_TASKS.insert(), rows)


@pytest.mark.asyncio
async def test_a_source_reports_its_last_success_and_its_latest_submitted_run(
    engine: AsyncEngine,
) -> None:
    await _add_scope(engine, "tenant-a", "scope-jira", "jira")
    await _add_runs(
        engine,
        _Run("completed", "tenant-a", "scope-jira", IngestionTaskState.COMPLETED, 0, 5),
        _Run("partial", "tenant-a", "scope-jira", IngestionTaskState.PARTIAL, 10, 40),
        _Run("failed", "tenant-a", "scope-jira", IngestionTaskState.FAILED, 20, 21),
    )

    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=10)

    assert report.sources == (
        SourceFreshness(
            tenant_id="tenant-a",
            source_scope_id="scope-jira",
            connector_type="jira",
            last_success_at=NOW + timedelta(minutes=40),
            last_run_status=IngestionTaskState.FAILED,
        ),
    )
    assert report.sources[0].last_success_at is not None
    assert report.sources[0].last_success_at.utcoffset() == timedelta(0)
    assert report.source_count == 1
    assert not report.truncated


@pytest.mark.asyncio
async def test_the_latest_run_is_the_last_submitted_not_the_last_completed(
    engine: AsyncEngine,
) -> None:
    await _add_scope(engine, "tenant-a", "scope-slow", "local")
    await _add_runs(
        engine,
        _Run("slow", "tenant-a", "scope-slow", IngestionTaskState.COMPLETED, 0, 90),
        _Run("quick", "tenant-a", "scope-slow", IngestionTaskState.CANCELLED, 30, 31),
    )

    [source] = (await SqlSourceFreshnessReader(engine).source_freshness(limit=10)).sources

    assert source.last_run_status is IngestionTaskState.CANCELLED
    assert source.last_success_at == NOW + timedelta(minutes=90)


@pytest.mark.asyncio
async def test_a_source_that_never_succeeded_has_no_last_success(engine: AsyncEngine) -> None:
    await _add_scope(engine, "tenant-a", "scope-new", "local")
    await _add_runs(
        engine,
        _Run("failed", "tenant-a", "scope-new", IngestionTaskState.FAILED, 0, 1),
        _Run("pending", "tenant-a", "scope-new", IngestionTaskState.PENDING, 5),
    )

    [source] = (await SqlSourceFreshnessReader(engine).source_freshness(limit=10)).sources

    assert source.last_success_at is None
    assert source.last_run_status is IngestionTaskState.PENDING


@pytest.mark.asyncio
async def test_sources_of_every_tenant_are_read_stalest_first(engine: AsyncEngine) -> None:
    await _add_scope(engine, "tenant-a", "scope-recent", "local")
    await _add_scope(engine, "tenant-b", "scope-old", "local")
    await _add_scope(engine, "tenant-b", "scope-never", "local")
    await _add_runs(
        engine,
        _Run("recent", "tenant-a", "scope-recent", IngestionTaskState.COMPLETED, 0, 30),
        _Run("old", "tenant-b", "scope-old", IngestionTaskState.COMPLETED, 0, 10),
        _Run("never", "tenant-b", "scope-never", IngestionTaskState.RUNNING, 0),
    )

    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=10)

    assert [(source.tenant_id, source.source_scope_id) for source in report.sources] == [
        ("tenant-b", "scope-never"),
        ("tenant-b", "scope-old"),
        ("tenant-a", "scope-recent"),
    ]


@pytest.mark.asyncio
async def test_the_limit_keeps_the_stalest_sources_and_counts_them_all(
    engine: AsyncEngine,
) -> None:
    for index in range(3):
        await _add_scope(engine, "tenant-a", f"scope-{index}", "local")
    await _add_runs(
        engine,
        *(
            _Run(
                f"run-{index}", "tenant-a", f"scope-{index}", IngestionTaskState.COMPLETED, 0, index
            )
            for index in range(3)
        ),
    )

    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=2)

    assert [source.source_scope_id for source in report.sources] == ["scope-0", "scope-1"]
    assert report.source_count == 3
    assert report.truncated


async def _add_connection(engine: AsyncEngine, tenant_id: str, source_key: str) -> None:
    """Store the project and the connection that runs of ``source_key`` belong to."""
    sessions = create_session_factory(engine)
    project_id, _, connection_id = source_key.partition("/")
    await SqlProjectRepository(sessions).create(
        Project(id=project_id, name=project_id, collection=project_id, tenant_id=tenant_id)
    )
    await SqlConnectionRepository(sessions).put(
        Connection(
            id=f"src-{connection_id}",
            tenant_id=tenant_id,
            project_id=project_id,
            connection_id=connection_id,
            source_key=source_key,
            source_type="jira",
            name=connection_id,
        ),
        expected_version=None,
    )


@pytest.mark.asyncio
async def test_every_run_of_a_connection_counts_toward_one_source(engine: AsyncEngine) -> None:
    """A backfill has a scope of its own, because its query differs from the usual one.

    Kills the mutant that groups by scope: a failed backfill stays the latest run of a
    source nothing runs again, so its alert never ends. The source keeps the scope it was
    first seen with, so its series do not change with each backfill.
    """
    key = "demo/demo-tickets"
    await _add_scope(engine, "tenant-a", "scope-usual", "jira", connection_id=key)
    await _add_scope(
        engine, "tenant-a", "scope-backfill", "jira", connection_id=key, registered_minute=10
    )
    await _add_runs(
        engine,
        _Run("usual-1", "tenant-a", "scope-usual", IngestionTaskState.COMPLETED, 0, 5),
        _Run("backfill", "tenant-a", "scope-backfill", IngestionTaskState.FAILED, 10, 11),
        _Run("usual-2", "tenant-a", "scope-usual", IngestionTaskState.COMPLETED, 20, 25),
    )

    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=10)

    assert report.sources == (
        SourceFreshness(
            tenant_id="tenant-a",
            source_scope_id="scope-usual",
            connector_type="jira",
            last_success_at=NOW + timedelta(minutes=25),
            last_run_status=IngestionTaskState.COMPLETED,
        ),
    )
    assert report.source_count == 1


@pytest.mark.asyncio
async def test_two_tenants_with_the_same_connection_key_stay_two_sources(
    engine: AsyncEngine,
) -> None:
    """Kills the mutant that groups by the connection's key alone."""
    for tenant in ("tenant-a", "tenant-b"):
        await _add_scope(engine, tenant, f"scope-{tenant}", "jira", connection_id="demo/tickets")
    await _add_runs(
        engine,
        _Run("a", "tenant-a", "scope-tenant-a", IngestionTaskState.FAILED, 0, 1),
        _Run("b", "tenant-b", "scope-tenant-b", IngestionTaskState.COMPLETED, 5, 6),
    )

    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=10)

    assert {(source.tenant_id, source.last_run_status) for source in report.sources} == {
        ("tenant-a", IngestionTaskState.FAILED),
        ("tenant-b", IngestionTaskState.COMPLETED),
    }


@pytest.mark.asyncio
async def test_a_connection_deleted_in_one_tenant_still_counts_in_another(
    engine: AsyncEngine,
) -> None:
    """Kills the mutant that looks the connection up by its key in every tenant."""
    key = "demo/tickets"
    await _add_connection(engine, "tenant-b", key)
    await SqlConnectionRepository(create_session_factory(engine)).set_status(
        tenant_id="tenant-b", source_key=key, status="deleted"
    )
    for tenant in ("tenant-a", "tenant-b"):
        await _add_scope(engine, tenant, f"scope-{tenant}", "jira", connection_id=key)
        await _add_runs(
            engine, _Run(tenant, tenant, f"scope-{tenant}", IngestionTaskState.FAILED, 0, 1)
        )

    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=10)

    assert [source.tenant_id for source in report.sources] == ["tenant-a"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reported"),
    [("active", True), ("error", True), ("deleting", False), ("deleted", False)],
)
async def test_a_deleted_connection_is_no_source_any_more(
    engine: AsyncEngine, status: ConnectionStatus, reported: bool
) -> None:
    """Its runs stay without a purge, but nothing will ever run it again.

    Kills the mutants: the status ignored, so its last failure alerts for good; and every
    status but ``active`` left out, which hides a connection that needs attention.
    """
    key = "demo/demo-tickets"
    await _add_connection(engine, "tenant-a", key)
    await SqlConnectionRepository(create_session_factory(engine)).set_status(
        tenant_id="tenant-a", source_key=key, status=status
    )
    await _add_scope(engine, "tenant-a", "scope-jira", "jira", connection_id=key)
    await _add_runs(
        engine, _Run("failed", "tenant-a", "scope-jira", IngestionTaskState.FAILED, 0, 1)
    )

    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=10)

    assert bool(report.sources) is reported
    assert report.source_count == int(reported)


@pytest.mark.asyncio
async def test_a_source_without_its_scope_record_has_an_unknown_connector_type(
    engine: AsyncEngine,
) -> None:
    await _add_runs(
        engine, _Run("orphan", "tenant-a", "scope-gone", IngestionTaskState.CANCELLED, 0, 1)
    )

    [source] = (await SqlSourceFreshnessReader(engine).source_freshness(limit=10)).sources

    assert source.connector_type == UNKNOWN_CONNECTOR_TYPE


@pytest.mark.asyncio
async def test_no_runs_read_as_no_sources(engine: AsyncEngine) -> None:
    report = await SqlSourceFreshnessReader(engine).source_freshness(limit=10)

    assert report.sources == ()
    assert report.source_count == 0


@pytest.mark.asyncio
async def test_an_unreadable_store_is_unavailable(tmp_path: Path) -> None:
    engine = create_control_plane_engine(f"sqlite+aiosqlite:///{tmp_path}/not-migrated.db")
    try:
        with pytest.raises(HarborUnavailableError):
            await SqlSourceFreshnessReader(engine).source_freshness(limit=10)
    finally:
        await engine.dispose()
