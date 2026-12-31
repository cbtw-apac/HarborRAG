"""Per-connection reads and purges over the ingestion control tables."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import assert_never

import pytest
from sqlalchemy import Delete, Select, Table, event, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection
from sqlalchemy.sql.base import Executable

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
    IngestionReliabilityRepository,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    PROJECTION_CLEANUP_JOBS,
    PROJECTION_MANIFESTS,
)
from harborrag_adapters.repositories.database.ingestion_control.summary_schema import (
    SUMMARY_SCOPES,
)
from harborrag_core.chunking import ConnectorType
from harborrag_core.contracts.errors import HarborConflictError
from harborrag_core.ingestion import (
    CleanupJobState,
    IngestionTask,
    IngestionTaskState,
    ProjectionCleanupJob,
    SourceIdentity,
)

from .ingestion_control_fixtures import (
    advance_to_verified,
    candidate,
    make_control_plane,
    sqlite_client,
)

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 10, 29, 9, tzinfo=UTC)
_CONNECTIONS = (("wiki", "scope-wiki"), ("other", "scope-other"))


def _identity(connection_id: str, scope: str, item: str) -> SourceIdentity:
    return SourceIdentity(
        tenant_id="DEFAULT",
        connector_type=ConnectorType.CONFLUENCE,
        connection_id=connection_id,
        source_item_id=item,
        source_scope_id=scope,
    )


def _task(task_id: str, scope: str, status: IngestionTaskState, *, minutes: int) -> IngestionTask:
    return IngestionTask(
        task_id=task_id,
        source_scope_id=scope,
        status=status,
        request={"tenant_id": "DEFAULT"},
        submitted_at=_NOW + timedelta(minutes=minutes),
    )


async def _publish(
    control_plane: IngestionControlPlaneDatabase, connection_id: str, scope: str, item: str
) -> str:
    version = candidate(item, source=_identity(connection_id, scope, item))
    await advance_to_verified(control_plane, version)
    await control_plane.publisher.publish(
        document_id=str(version.document_id),
        candidate_document_version_id=str(version.document_version_id),
    )
    return str(version.document_id)


async def _retire_and_clean(control_plane: IngestionControlPlaneDatabase, document_id: str) -> None:
    """Retire a published document and finish its cleanup, as a removal does before a purge."""
    await control_plane.publisher.retire_removed(document_id=document_id)
    for job in await control_plane.reliability.pending_cleanup_jobs(
        tenant_id="DEFAULT", document_ids=[document_id]
    ):
        claim = await control_plane.reliability.claim_cleanup(job.cleanup_job_id)
        assert claim is not None
        assert await control_plane.reliability.complete_cleanup(claim)


@pytest.mark.asyncio
async def test_connection_records_read_and_purge_only_their_connection(tmp_path: Path) -> None:
    """Reads and the purge reach one connection's documents, scopes and runs, no other."""
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        for connection_id, scope in (("wiki", "scope-wiki"), ("other", "scope-other")):
            await control_plane.source_scans.register_scope(
                source_scope_id=scope,
                connector_type="confluence",
                connection_id=connection_id,
                configuration_fingerprint="connection-1",
            )
        mine = await _publish(control_plane, "wiki", "scope-wiki", "page-1")
        theirs = await _publish(control_plane, "other", "scope-other", "page-2")
        tasks = control_plane.tasks
        await tasks.register(_task("old", "scope-wiki", IngestionTaskState.PENDING, minutes=0))
        await tasks.transition("old", IngestionTaskState.RUNNING)
        await tasks.transition("old", IngestionTaskState.COMPLETED, summary={"failed": 0})
        await tasks.register(_task("new", "scope-wiki", IngestionTaskState.PENDING, minutes=5))
        await tasks.register(
            _task("elsewhere", "scope-other", IngestionTaskState.PENDING, minutes=9)
        )
        records = control_plane.connection_records
        key = {"tenant_id": "DEFAULT", "connection_id": "wiki"}

        assert await records.active_document_ids(**key) == [mine]
        assert await records.document_count(**key) == 1
        assert await records.source_scope_ids(**key) == ["scope-wiki"]
        latest = await records.latest_task(**key)
        active = await records.active_task(**key)
        assert latest is not None and latest.task_id == "new"
        assert active is not None and active.task_id == "new"
        assert await records.active_task(tenant_id="OTHER", connection_id="wiki") is None

        await _retire_and_clean(control_plane, mine)
        counts = await records.purge(**key)

        assert (counts.documents, counts.source_scopes, counts.tasks) == (1, 1, 2)
        assert await records.latest_task(**key) is None
        assert await records.active_document_ids(**key) == []
        assert await records.active_document_ids(tenant_id="DEFAULT", connection_id="other") == [
            theirs
        ]
        assert await tasks.get("elsewhere") is not None


@pytest.mark.asyncio
async def test_the_source_scopes_and_published_state_of_many_connections_read_in_one_go(
    tmp_path: Path,
) -> None:
    """One read returns every asked connection's scopes and whether it has published."""
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        for connection_id, scope in (
            ("wiki", "scope-wiki"),
            ("wiki", "scope-wiki-2"),
            ("drafts", "scope-drafts"),
            ("other", "scope-other"),
        ):
            await control_plane.source_scans.register_scope(
                source_scope_id=scope,
                connector_type="confluence",
                connection_id=connection_id,
                configuration_fingerprint="connection-1",
            )
        await _publish(control_plane, "wiki", "scope-wiki", "page-1")
        await _publish(control_plane, "wiki", "scope-wiki", "page-2")
        records = control_plane.connection_records
        asked = ["wiki", "drafts", "missing"]

        scopes = await records.source_scope_ids_by_connection(
            tenant_id="DEFAULT", connection_ids=asked
        )
        published = await records.published_connection_ids(
            tenant_id="DEFAULT", connection_ids=asked
        )

        assert scopes == {
            "wiki": ["scope-wiki", "scope-wiki-2"],
            "drafts": ["scope-drafts"],
            "missing": [],
        }
        assert published == {"wiki"}
        assert (
            await records.published_connection_ids(tenant_id="OTHER", connection_ids=asked) == set()
        )
        assert (
            await records.source_scope_ids_by_connection(tenant_id="DEFAULT", connection_ids=[])
            == {}
        )


async def _counts(tmp_path: Path, table: Table, column: str) -> dict[str, int]:
    """Return the row count of ``table`` by value of ``column``, on its own client."""
    client = sqlite_client(tmp_path / "control-plane.db")
    await client.connect()
    try:
        async with client.sessions() as session:
            statement = select(table.c[column], func.count()).group_by(table.c[column])
            return {str(key): int(count) for key, count in await session.execute(statement)}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_purge_removes_the_manifests_cleanup_jobs_and_summary_state_of_its_documents(
    tmp_path: Path,
) -> None:
    """A purge leaves no manifest, cleanup job or summary scope row of its connection.

    None of those tables has a foreign key to ``documents``, so nothing cascades to them.
    The other connection keeps every row. A retired document still counts as one of its
    connection's documents, which is how a retried removal finds its cleanup.

    Mutants killed: the purge deleting only runs, documents and scopes, which leaves a
    manifest, a completed cleanup job and the scope's summary state behind for good;
    ``document_ids`` keeping only active documents.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        for connection_id, scope in _CONNECTIONS:
            await control_plane.source_scans.register_scope(
                source_scope_id=scope,
                connector_type="confluence",
                connection_id=connection_id,
                configuration_fingerprint="connection-1",
            )
        mine = await _publish(control_plane, "wiki", "scope-wiki", "page-1")
        theirs = await _publish(control_plane, "other", "scope-other", "page-2")
        for document_id in (mine, theirs):
            await control_plane.publisher.retire_removed(document_id=document_id)
        jobs = await control_plane.reliability.pending_cleanup_jobs(
            tenant_id="DEFAULT", document_ids=[mine]
        )
        for job in jobs:
            claim = await control_plane.reliability.claim_cleanup(job.cleanup_job_id)
            assert claim is not None
            assert await control_plane.reliability.complete_cleanup(claim)
        before = {
            "manifests": await _counts(tmp_path, PROJECTION_MANIFESTS, "document_id"),
            "jobs": await _counts(tmp_path, PROJECTION_CLEANUP_JOBS, "document_id"),
            "scopes": await _counts(tmp_path, SUMMARY_SCOPES, "source_scope_id"),
        }

        records = control_plane.connection_records
        key = {"tenant_id": "DEFAULT", "connection_id": "wiki"}
        assert await records.active_document_ids(**key) == []
        assert await records.document_ids(**key) == [mine]

        await records.purge(**key)

        assert before == {
            "manifests": {mine: 1, theirs: 1},
            "jobs": {mine: 1, theirs: 1},
            "scopes": {"scope-wiki": 1, "scope-other": 1},
        }
        assert await _counts(tmp_path, PROJECTION_MANIFESTS, "document_id") == {theirs: 1}
        assert await _counts(tmp_path, PROJECTION_CLEANUP_JOBS, "document_id") == {theirs: 1}
        assert await _counts(tmp_path, SUMMARY_SCOPES, "source_scope_id") == {"scope-other": 1}


async def _move_job(
    reliability: IngestionReliabilityRepository, job: ProjectionCleanupJob, state: CleanupJobState
) -> ProjectionCleanupJob:
    """Take a pending cleanup job to ``state`` the way a worker would; return its claim."""
    if state is CleanupJobState.PENDING:
        return job
    claim = await reliability.claim_cleanup(job.cleanup_job_id)
    assert claim is not None
    match state:
        case CleanupJobState.RUNNING:
            pass
        case CleanupJobState.COMPLETED:
            assert await reliability.complete_cleanup(claim)
        case CleanupJobState.FAILED:
            assert await reliability.fail_cleanup(claim, safe_error_code="cleanup_failed")
        case CleanupJobState.CANCELLED:
            assert await reliability.cancel_cleanup(claim, safe_reason_code="cleanup_cancelled")
        case _:
            assert_never(state)
    return claim


@pytest.mark.asyncio
async def test_purge_preserves_retryable_cleanup_until_all_jobs_finish(tmp_path: Path) -> None:
    """Unfinished jobs need the document join, as well as the manifest, for retry."""
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        await control_plane.source_scans.register_scope(
            source_scope_id="scope-wiki",
            connector_type="confluence",
            connection_id="wiki",
            configuration_fingerprint="connection-1",
        )
        reliability = control_plane.reliability
        jobs = {}
        for state in CleanupJobState:
            document_id = await _publish(control_plane, "wiki", "scope-wiki", f"page-{state}")
            await control_plane.publisher.retire_removed(document_id=document_id)
            (job,) = await reliability.pending_cleanup_jobs(
                tenant_id="DEFAULT", document_ids=[document_id]
            )
            jobs[state] = await _move_job(reliability, job, state)

        records = control_plane.connection_records
        key = {"tenant_id": "DEFAULT", "connection_id": "wiki"}
        unfinished = sorted(
            str(jobs[state].document_id)
            for state in (CleanupJobState.PENDING, CleanupJobState.FAILED, CleanupJobState.RUNNING)
        )
        assert await records.unfinished_document_ids(**key, limit=1) == unfinished[:1]
        assert await records.unfinished_document_ids(**key, limit=10) == unfinished
        assert not await records.unfinished_document_ids(
            tenant_id="OTHER", connection_id="wiki", limit=10
        )
        assert not await records.unfinished_document_ids(
            tenant_id="DEFAULT", connection_id="other", limit=10
        )
        with pytest.raises(ValueError, match="positive"):
            await records.unfinished_document_ids(**key, limit=0)
        with pytest.raises(HarborConflictError):
            await records.purge(**key)

        all_documents = {str(job.document_id): 1 for job in jobs.values()}
        assert await _counts(tmp_path, PROJECTION_CLEANUP_JOBS, "document_id") == all_documents
        assert await _counts(tmp_path, PROJECTION_MANIFESTS, "document_id") == all_documents
        running = jobs[CleanupJobState.RUNNING]
        assert await reliability.fail_cleanup(running, safe_error_code="worker_failed")
        pending = await reliability.pending_cleanup_jobs(tenant_id="DEFAULT")
        assert sorted(str(job.document_id) for job in pending) == unfinished
        with pytest.raises(HarborConflictError):
            await records.purge(**key)
        for retry in pending:
            claim = await reliability.claim_cleanup(retry.cleanup_job_id)
            assert claim is not None
            assert await reliability.complete_cleanup(claim)
        assert await records.unfinished_document_ids(**key, limit=10) == []
        await records.purge(**key)
        assert await records.document_ids(**key) == []
        assert await _counts(tmp_path, PROJECTION_CLEANUP_JOBS, "document_id") == {}
        assert await _counts(tmp_path, PROJECTION_MANIFESTS, "document_id") == {}


def _lock_or_delete(statement: Executable) -> str | None:
    """Name a statement by the table it locks, or ``delete``, or return ``None``.

    SQLite drops ``FOR UPDATE``, so a select is compiled for PostgreSQL to see its lock.
    """
    if isinstance(statement, Delete):
        return "delete"
    if not isinstance(statement, Select):
        return None
    if "FOR UPDATE" not in str(statement.compile(dialect=postgresql.dialect())):
        return None
    (table,) = statement.get_final_froms()
    return f"lock {table}"


def _postgres_text(statement: Executable) -> tuple[str, dict[str, object]]:
    """Return a statement's PostgreSQL text on one line, and its bound values."""
    compiled = statement.compile(dialect=postgresql.dialect())
    return " ".join(str(compiled).split()), dict(compiled.params)


_PURGED_DOCUMENTS = (
    "SELECT documents.document_id FROM documents WHERE documents.tenant_id = "
    "%(tenant_id_1)s AND documents.connection_id = %(connection_id_1)s"
)
_ROW_LOCKS = {
    "lock documents": f"{_PURGED_DOCUMENTS} ORDER BY documents.document_id FOR UPDATE",
    "lock document_versions": (
        "SELECT document_versions.document_version_id FROM document_versions WHERE "
        f"document_versions.document_id IN ({_PURGED_DOCUMENTS}) "
        "ORDER BY document_versions.document_version_id FOR UPDATE"
    ),
}
"""The purge's two row locks as PostgreSQL runs them.

Each takes this connection's rows only, in key order, and waits for a row another writer
holds.
"""


@pytest.mark.asyncio
async def test_purge_locks_the_tenant_then_documents_then_versions_before_deleting(
    tmp_path: Path,
) -> None:
    """A purge takes the locks it shares with other writers before its first delete.

    The tenant's summary lock comes first, then the connection's documents, then their
    versions. That is the order publish, retire and version restore take them, whether
    summaries are on or off. Each row lock takes only this tenant's rows of this
    connection, in key order as topology reconcile takes documents, and waits for a row
    another writer holds.

    Mutants killed: the purge without the tenant lock, without the documents lock, or
    without the versions lock, each of which can deadlock with one of those writers;
    either row lock unordered, which can deadlock with a writer that locks several of
    the same rows in key order; the documents lock over every tenant's documents, or the
    versions lock over every version; either lock with ``SKIP LOCKED``, which deletes
    past a row another writer holds, or ``NOWAIT``, which fails the purge instead of
    waiting; the documents lock taken ``FOR SHARE``.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        await control_plane.source_scans.register_scope(
            source_scope_id="scope-wiki",
            connector_type="confluence",
            connection_id="wiki",
            configuration_fingerprint="connection-1",
        )
        document_id = await _publish(control_plane, "wiki", "scope-wiki", "page-1")
        await _retire_and_clean(control_plane, document_id)
        records = control_plane.connection_records
        statements: list[Executable] = []

        def record(
            conn: Connection,
            clauseelement: Executable,
            multiparams: object,
            params: object,
            execution_options: object,
        ) -> None:
            statements.append(clauseelement)

        engine = records._client.raw.sync_engine
        event.listen(engine, "before_execute", record)
        try:
            await records.purge(tenant_id="DEFAULT", connection_id="wiki")
        finally:
            event.remove(engine, "before_execute", record)

    named = [(_lock_or_delete(statement), statement) for statement in statements]
    assert [name for name, _ in named if name is not None] == [
        "lock summary_tenants",
        "lock documents",
        "lock document_versions",
        *["delete"] * 9,
    ]
    bound = {"tenant_id_1": "DEFAULT", "connection_id_1": "wiki"}
    row_locks = {name: _postgres_text(lock) for name, lock in named if name in _ROW_LOCKS}
    assert row_locks == {name: (text, bound) for name, text in _ROW_LOCKS.items()}
