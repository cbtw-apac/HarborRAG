"""Per-connection reads and purges over the ingestion control tables.

A connection is identified here by ``(tenant_id, connection_id)``, where
``connection_id`` is the connection's ``source_key``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import (
    ColumnElement,
    CompoundSelect,
    Result,
    Select,
    and_,
    delete,
    exists,
    func,
    or_,
    select,
)
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.contracts.errors import HarborConflictError
from harborrag_core.ingestion import (
    CleanupJobState,
    DocumentVersionState,
    IngestionTask,
    IngestionTaskState,
)

from .schema import (
    DOCUMENT_FAILURES,
    DOCUMENT_VERSIONS,
    DOCUMENTS,
    INGESTION_TASKS,
    PROJECTION_CLEANUP_JOBS,
    PROJECTION_MANIFESTS,
    SOURCE_SCOPES,
)
from .summary_intent import lock_summary_tenant
from .summary_schema import SUMMARY_BINDINGS, SUMMARY_CACHE, SUMMARY_SCOPES
from .tasks import _task_from_row

_ACTIVE_TASK_STATES = (
    IngestionTaskState.PENDING.value,
    IngestionTaskState.RUNNING.value,
    IngestionTaskState.PAUSED.value,
)
_FINISHED_CLEANUP_STATES = (CleanupJobState.COMPLETED.value, CleanupJobState.CANCELLED.value)
"""Cleanup job states in which no worker holds the job, so a purge may delete it.

They are not final. Retiring the version again, or failing it in a release, reopens its
job as pending.
"""
_ENDED_VERSION_STATES = (DocumentVersionState.RETIRED, DocumentVersionState.FAILED)
"""Version states whose cleanup is decided by the job queued when the version ended."""
_UNPUBLISHED_VERSION_STATES = tuple(
    state
    for state in DocumentVersionState
    if state
    not in {
        DocumentVersionState.ACTIVE,
        *_ENDED_VERSION_STATES,
        DocumentVersionState.PURGING,
        DocumentVersionState.PURGED,
    }
)
"""Version states an ingestion passes through before it publishes the version."""


@dataclass(frozen=True, slots=True)
class ConnectionPurgeCounts:
    """Rows removed by a purge."""

    documents: int
    source_scopes: int
    tasks: int


@dataclass(frozen=True, slots=True)
class UncleanedVersion:
    """An indexed document version that no cleanup covers.

    Attributes:
        document_id: Document the version belongs to.
        document_version_id: The version whose points and graph records are still stored.
        unpublished: The run that indexed the version ended before publishing or failing
            it, so the version still has to be marked failed.
    """

    document_id: str
    document_version_id: str
    unpublished: bool


class UnfinishedCleanupError(HarborConflictError):
    """A purge must wait for projection cleanup to finish."""


class ConnectionRecordRepository:
    """Documents, scopes and runs of one connection.

    Args:
        client: The control plane's shared client.
    """

    def __init__(self, client: SQLAlchemyDBClient) -> None:
        self._client = client

    async def active_document_ids(self, *, tenant_id: str, connection_id: str) -> list[str]:
        """Documents of the connection that still have a published version."""
        statement = (
            select(DOCUMENTS.c.document_id)
            .where(
                DOCUMENTS.c.tenant_id == tenant_id,
                DOCUMENTS.c.connection_id == connection_id,
                DOCUMENTS.c.active_document_version_id.is_not(None),
            )
            .order_by(DOCUMENTS.c.document_id)
        )
        async with self._client.sessions() as session:
            return [str(value) for value in (await session.execute(statement)).scalars()]

    async def document_ids(self, *, tenant_id: str, connection_id: str) -> list[str]:
        """Every document of the connection, the ones already retired included."""
        statement = _connection_documents(tenant_id, connection_id).order_by(
            DOCUMENTS.c.document_id
        )
        async with self._client.sessions() as session:
            return [str(value) for value in (await session.execute(statement)).scalars()]

    async def unfinished_document_ids(
        self, *, tenant_id: str, connection_id: str, limit: int
    ) -> list[str]:
        """Return one bounded batch of documents with outstanding jobs, including running jobs.

        Read the first batch again after cleanup. Finished jobs leave the result set.

        Args:
            tenant_id: Tenant that owns the connection.
            connection_id: The connection's source key.
            limit: Maximum documents to return, at least one.

        Returns:
            Document IDs in ID order.
        """
        if limit < 1:
            raise ValueError("cleanup batch size must be positive")
        documents = _connection_documents(tenant_id, connection_id)
        statement = (
            _unfinished_documents(documents)
            .distinct()
            .order_by(PROJECTION_CLEANUP_JOBS.c.document_id)
            .limit(limit)
        )
        async with self._client.sessions() as session:
            return list(await session.scalars(statement))

    async def uncleaned_versions(
        self, *, tenant_id: str, connection_id: str
    ) -> list[UncleanedVersion]:
        """Indexed versions of the connection that no cleanup will reach on its own.

        A run that was stopped from outside leaves its version unpublished. Such a version
        counts whatever its cleanup job says, because a finished job may belong to an
        earlier indexing of the same version. A retired or failed version counts when no job
        was ever queued, or when a replay cancelled its job and nothing queued it again. A
        cleanup an operator cancelled has a reason code and stays cancelled.

        Args:
            tenant_id: Tenant that owns the connection.
            connection_id: The connection's source key.

        Returns:
            The versions in ID order; published versions are not among them.
        """
        statement = _uncleaned_versions(
            _connection_documents(tenant_id, connection_id), _UNPUBLISHED_VERSION_STATES
        ).order_by(DOCUMENT_VERSIONS.c.document_version_id)
        async with self._client.sessions() as session:
            return [
                UncleanedVersion(
                    str(document_id),
                    str(version_id),
                    unpublished=DocumentVersionState(status) in _UNPUBLISHED_VERSION_STATES,
                )
                for document_id, version_id, status in await session.execute(statement)
            ]

    async def document_count(self, *, tenant_id: str, connection_id: str) -> int:
        """How many of the connection's documents are published."""
        statement = select(func.count()).where(
            DOCUMENTS.c.tenant_id == tenant_id,
            DOCUMENTS.c.connection_id == connection_id,
            DOCUMENTS.c.active_document_version_id.is_not(None),
        )
        async with self._client.sessions() as session:
            return int((await session.execute(statement)).scalar_one())

    async def source_scope_ids_by_connection(
        self, *, tenant_id: str, connection_ids: Sequence[str]
    ) -> dict[str, list[str]]:
        """The source scopes of each connection, read in one query; ``[]`` for none."""
        found: dict[str, list[str]] = {connection_id: [] for connection_id in connection_ids}
        if not found:
            return found
        statement = (
            select(SOURCE_SCOPES.c.connection_id, SOURCE_SCOPES.c.source_scope_id)
            .where(
                SOURCE_SCOPES.c.tenant_id == tenant_id,
                SOURCE_SCOPES.c.connection_id.in_(list(found)),
            )
            .order_by(SOURCE_SCOPES.c.connection_id, SOURCE_SCOPES.c.source_scope_id)
        )
        async with self._client.sessions() as session:
            for connection_id, source_scope_id in await session.execute(statement):
                found[str(connection_id)].append(str(source_scope_id))
        return found

    async def published_connection_ids(
        self, *, tenant_id: str, connection_ids: Sequence[str]
    ) -> set[str]:
        """The connections with at least one published document, read in one query."""
        asked = list(dict.fromkeys(connection_ids))
        if not asked:
            return set()
        statement = select(
            *(
                exists()
                .where(
                    DOCUMENTS.c.tenant_id == tenant_id,
                    DOCUMENTS.c.connection_id == connection_id,
                    DOCUMENTS.c.active_document_version_id.is_not(None),
                )
                .label(f"published_{index}")
                for index, connection_id in enumerate(asked)
            )
        )
        async with self._client.sessions() as session:
            row = (await session.execute(statement)).one()
        return {
            connection_id for connection_id, published in zip(asked, row, strict=True) if published
        }

    async def source_scope_ids(self, *, tenant_id: str, connection_id: str) -> list[str]:
        """Every source scope the connection has been ingested under."""
        statement = (
            select(SOURCE_SCOPES.c.source_scope_id)
            .where(
                SOURCE_SCOPES.c.tenant_id == tenant_id,
                SOURCE_SCOPES.c.connection_id == connection_id,
            )
            .order_by(SOURCE_SCOPES.c.source_scope_id)
        )
        async with self._client.sessions() as session:
            return [str(value) for value in (await session.execute(statement)).scalars()]

    async def source_keys(self, *, tenant_id: str) -> frozenset[str]:
        """Every connection the tenant's runs were registered under, deleted ones included.

        A connection removed without a purge keeps its source scopes, so its runs stay
        findable by its source key.
        """
        statement = (
            select(SOURCE_SCOPES.c.connection_id)
            .where(SOURCE_SCOPES.c.tenant_id == tenant_id)
            .distinct()
        )
        async with self._client.sessions() as session:
            return frozenset(str(value) for value in (await session.execute(statement)).scalars())

    async def latest_task(self, *, tenant_id: str, connection_id: str) -> IngestionTask | None:
        """The connection's most recently submitted run, or None."""
        return await self._one_task(tenant_id, connection_id, active_only=False)

    async def active_task(self, *, tenant_id: str, connection_id: str) -> IngestionTask | None:
        """The connection's pending, running or paused run, or None."""
        return await self._one_task(tenant_id, connection_id, active_only=True)

    async def purge(self, *, tenant_id: str, connection_id: str) -> ConnectionPurgeCounts:
        """Delete the connection's runs, documents and scopes, with the rows they leave.

        Document versions cascade with their documents. Finished cleanup jobs, manifests,
        failure records and the scopes' summary state have no foreign key to them, so they
        are deleted here, in the same transaction.

        A cached summary goes too, unless another scope's binding names it. Only the bindings
        tell whose summary it is, so the purge cannot find one of an earlier document
        version, or a partial one of content that needed more than one model call. Those
        stay in the cache.

        Before any delete it takes the tenant's summary lock, then locks the connection's
        documents, then their versions, each in key order. Publish, retire, version
        restore and summary processing take the locks they share with the purge in that
        order, whether summaries are on or off, so none of them can deadlock with it.

        Args:
            tenant_id: Tenant that owns the connection.
            connection_id: The connection's source key.

        Returns:
            How many rows of each kind were deleted.

        Raises:
            UnfinishedCleanupError: A version's points may still be stored, and its
                manifest is the only record of them. Its cleanup job is unfinished, or
                nothing has cleaned it since it was indexed. The removal can retry.
        """
        jobs = PROJECTION_CLEANUP_JOBS
        manifests = PROJECTION_MANIFESTS
        scopes = select(SOURCE_SCOPES.c.source_scope_id).where(
            SOURCE_SCOPES.c.tenant_id == tenant_id,
            SOURCE_SCOPES.c.connection_id == connection_id,
        )
        documents = _connection_documents(tenant_id, connection_id)
        async with self._client.sessions.begin() as session:
            await lock_summary_tenant(session, tenant_id)
            await _lock_documents_and_versions(session, documents)
            if await session.scalar(select(_unfinished_documents(documents).exists())):
                raise UnfinishedCleanupError("projection cleanup is still outstanding")
            uncleaned = _uncleaned_versions(
                documents, (*_UNPUBLISHED_VERSION_STATES, DocumentVersionState.ACTIVE)
            )
            if await session.scalar(select(uncleaned.exists())):
                raise UnfinishedCleanupError("an indexed document version was never cleaned")
            tasks = await session.execute(
                delete(INGESTION_TASKS).where(
                    INGESTION_TASKS.c.tenant_id == tenant_id,
                    INGESTION_TASKS.c.source_scope_id.in_(scopes.scalar_subquery()),
                )
            )
            await session.execute(
                delete(jobs).where(
                    jobs.c.document_id.in_(documents.scalar_subquery()),
                    jobs.c.status.in_(_FINISHED_CLEANUP_STATES),
                )
            )
            await session.execute(
                delete(manifests).where(manifests.c.document_id.in_(documents.scalar_subquery()))
            )
            await session.execute(
                delete(DOCUMENT_FAILURES).where(
                    DOCUMENT_FAILURES.c.document_id.in_(documents.scalar_subquery())
                )
            )
            await session.execute(
                delete(SUMMARY_CACHE).where(
                    SUMMARY_CACHE.c.tenant_id == tenant_id,
                    SUMMARY_CACHE.c.artifact_hash.in_(_own_summary_hashes(tenant_id, scopes)),
                )
            )
            for summaries in (SUMMARY_BINDINGS, SUMMARY_SCOPES):
                await session.execute(
                    delete(summaries).where(
                        summaries.c.tenant_id == tenant_id,
                        summaries.c.source_scope_id.in_(scopes.scalar_subquery()),
                    )
                )
            documents_deleted = await session.execute(
                delete(DOCUMENTS).where(
                    DOCUMENTS.c.tenant_id == tenant_id,
                    DOCUMENTS.c.connection_id == connection_id,
                )
            )
            scope_rows = await session.execute(
                delete(SOURCE_SCOPES).where(
                    SOURCE_SCOPES.c.tenant_id == tenant_id,
                    SOURCE_SCOPES.c.connection_id == connection_id,
                )
            )
        return ConnectionPurgeCounts(
            documents=_rowcount(documents_deleted),
            source_scopes=_rowcount(scope_rows),
            tasks=_rowcount(tasks),
        )

    async def _one_task(
        self, tenant_id: str, connection_id: str, *, active_only: bool
    ) -> IngestionTask | None:
        """Return the newest run of the connection, optionally only an active one."""
        scopes = select(SOURCE_SCOPES.c.source_scope_id).where(
            SOURCE_SCOPES.c.tenant_id == tenant_id,
            SOURCE_SCOPES.c.connection_id == connection_id,
        )
        statement = select(INGESTION_TASKS).where(
            INGESTION_TASKS.c.tenant_id == tenant_id,
            INGESTION_TASKS.c.source_scope_id.in_(scopes.scalar_subquery()),
        )
        if active_only:
            statement = statement.where(INGESTION_TASKS.c.status.in_(_ACTIVE_TASK_STATES))
        statement = statement.order_by(
            INGESTION_TASKS.c.submitted_at.desc(), INGESTION_TASKS.c.task_id.desc()
        ).limit(1)
        async with self._client.sessions() as session:
            row = (await session.execute(statement)).mappings().one_or_none()
        return _task_from_row(row) if row is not None else None


def _rowcount(result: Result[Any]) -> int:
    """Rows a DML statement touched."""
    return int(cast(CursorResult[Any], result).rowcount or 0)


def _connection_documents(tenant_id: str, connection_id: str) -> Select[tuple[str]]:
    return select(DOCUMENTS.c.document_id).where(
        DOCUMENTS.c.tenant_id == tenant_id,
        DOCUMENTS.c.connection_id == connection_id,
    )


def _own_summary_hashes(tenant_id: str, scopes: Select[tuple[str]]) -> CompoundSelect[tuple[str]]:
    """Select the hashes of the cached summaries that no binding outside ``scopes`` names.

    The hash stands for the text. The same summary is cached under the key its binding
    names and under the key of the model call that wrote it, so a key alone would leave
    the text behind.

    Args:
        tenant_id: Tenant of the bindings and the cache.
        scopes: The source scopes of one connection.

    Returns:
        A select of ``artifact_hash``.
    """
    bindings, cache = SUMMARY_BINDINGS.c, SUMMARY_CACHE.alias("named_summaries").c
    named = select(bindings.binding["generation_key"].as_string()).where(
        bindings.tenant_id == tenant_id
    )
    hashes = select(cache.artifact_hash).where(cache.tenant_id == tenant_id)
    own = bindings.source_scope_id.in_(scopes)
    return hashes.where(cache.generation_key.in_(named.where(own))).except_(
        hashes.where(cache.generation_key.in_(named.where(~own)))
    )


def _unfinished_documents(documents: Select[tuple[str]]) -> Select[tuple[str]]:
    jobs = PROJECTION_CLEANUP_JOBS
    return select(jobs.c.document_id).where(
        jobs.c.document_id.in_(documents),
        jobs.c.status.not_in(_FINISHED_CLEANUP_STATES),
    )


def _uncleaned_versions(
    documents: Select[tuple[str]], uncovered_states: Sequence[DocumentVersionState]
) -> Select[tuple[str, str, str]]:
    """Select the documents' indexed versions that no cleanup covers.

    Only a version with a manifest has points. The manifest is saved before the first
    point is written, so it also covers a run that stopped while indexing.

    Args:
        documents: Documents whose versions are read.
        uncovered_states: States in which a cleanup job, if any, says nothing about the
            version's current points.

    Returns:
        A select of document ID, version ID and version state.
    """
    versions, jobs = DOCUMENT_VERSIONS, PROJECTION_CLEANUP_JOBS
    return (
        select(versions.c.document_id, versions.c.document_version_id, versions.c.status)
        .join(
            PROJECTION_MANIFESTS,
            PROJECTION_MANIFESTS.c.document_version_id == versions.c.document_version_id,
        )
        .outerjoin(jobs, jobs.c.document_version_id == versions.c.document_version_id)
        .where(
            versions.c.document_id.in_(documents),
            or_(
                versions.c.status.in_(uncovered_states),
                and_(
                    versions.c.status.in_(_ENDED_VERSION_STATES),
                    or_(jobs.c.cleanup_job_id.is_(None), _cancelled_by_replay()),
                ),
            ),
        )
    )


def _cancelled_by_replay() -> ColumnElement[bool]:
    """Match a job a replay cancelled; one a worker or an operator cancelled has a reason."""
    jobs = PROJECTION_CLEANUP_JOBS
    return and_(
        jobs.c.status == CleanupJobState.CANCELLED.value,
        jobs.c.last_error_code.is_(None),
    )


async def _lock_documents_and_versions(
    session: AsyncSession, documents: Select[tuple[str]]
) -> None:
    """Lock the selected documents, then their versions, in the order other writers use.

    Rows are locked in key order, documents by ID as topology reconcile locks them, so
    two transactions that lock several of the same rows wait instead of deadlocking.
    """
    await session.execute(documents.order_by(DOCUMENTS.c.document_id).with_for_update())
    await session.execute(
        select(DOCUMENT_VERSIONS.c.document_version_id)
        .where(DOCUMENT_VERSIONS.c.document_id.in_(documents.scalar_subquery()))
        .order_by(DOCUMENT_VERSIONS.c.document_version_id)
        .with_for_update()
    )
