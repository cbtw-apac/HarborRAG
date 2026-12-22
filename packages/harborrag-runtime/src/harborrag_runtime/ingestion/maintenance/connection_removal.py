"""Removal of one connection's documents from every store.

The connection row and its secrets are left to the caller, which removes them last.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_adapters.repositories.database.ingestion_control.connection_records import (
    UnfinishedCleanupError,
)
from harborrag_core.ingestion import DocumentVersionState
from harborrag_core.observability.log_events import log_event
from harborrag_core.ports import KnowledgeGraphRepositoryPort
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupService

logger = logging.getLogger("harborrag.runtime.ingestion.connection_removal")

_RETIREMENT_CONCURRENCY = 8
_CLEANUP_BATCH = 100


class ConnectionRemovalIncompleteError(RuntimeError):
    """Some projections could not be cleaned; the removal must run again."""


@dataclass(frozen=True, slots=True)
class ConnectionRemovalSummary:
    """What one removal pass did.

    Attributes:
        documents_retired: Active documents this pass retired.
        cleanup_completed: Projection cleanup jobs this pass completed.
        source_scopes: Source scopes whose graph data this pass deleted.
        purged: Whether the pass also deleted the connection's records from Postgres.
    """

    documents_retired: int
    cleanup_completed: int
    source_scopes: int
    purged: bool


class ConnectionRemovalService:
    """Retire, clean and optionally purge everything one connection ingested.

    Args:
        control: Control-plane database with the connection's records.
        cleanup: Projection cleanup that removes retired documents' vectors and graph data.
        graph: Graph store whose source scopes are deleted.
    """

    def __init__(
        self,
        *,
        control: IngestionControlPlaneDatabase,
        cleanup: ProjectionCleanupService,
        graph: KnowledgeGraphRepositoryPort,
    ) -> None:
        self._control = control
        self._cleanup = cleanup
        self._graph = graph

    async def remove(
        self, *, tenant_id: str, source_key: str, purge: bool = False
    ) -> ConnectionRemovalSummary:
        """Remove the connection's documents; safe to run again after a failure.

        Run it only while no ingestion of the connection is active: versions a stopped
        ingestion left unpublished are failed and cleaned too. Drain outstanding jobs in
        batches, including those left on previously retired documents. A failed job or a
        job another worker still holds blocks the purge.

        Args:
            tenant_id: Tenant that owns the connection.
            source_key: The connection's key in ingestion records.
            purge: Also delete its runs, documents and scopes from Postgres.

        Returns:
            Counts of what this pass removed.

        Raises:
            ConnectionRemovalIncompleteError: A cleanup failed or another worker still holds it.
        """
        records = self._control.connection_records
        document_ids = await records.active_document_ids(
            tenant_id=tenant_id, connection_id=source_key
        )
        await self._retire(document_ids)
        await self._queue_missing_cleanups(tenant_id, source_key)
        completed = await self._drain_cleanup(tenant_id, source_key)
        scopes = await records.source_scope_ids(tenant_id=tenant_id, connection_id=source_key)
        context = StorageOperationContext.system(tenant_id, operation_kind="delete_connection")
        for scope in scopes:
            await self._graph.delete_source_scope(scope, context=context)
        if purge:
            try:
                await records.purge(tenant_id=tenant_id, connection_id=source_key)
            except UnfinishedCleanupError as pending:
                raise ConnectionRemovalIncompleteError(
                    "cleanup changed during removal"
                ) from pending
        log_event(
            logger,
            "ingestion.connection_removal_completed",
            documents_count=len(document_ids),
            cleaned_count=completed,
            scopes_count=len(scopes),
            mode="purge" if purge else "retire",
        )
        return ConnectionRemovalSummary(len(document_ids), completed, len(scopes), purge)

    async def _retire(self, document_ids: Sequence[str]) -> None:
        """Retire every document with bounded concurrency."""
        for start in range(0, len(document_ids), _RETIREMENT_CONCURRENCY):
            async with asyncio.TaskGroup() as group:
                for document_id in document_ids[start : start + _RETIREMENT_CONCURRENCY]:
                    group.create_task(
                        self._control.publisher.retire_removed(document_id=document_id)
                    )

    async def _queue_missing_cleanups(self, tenant_id: str, source_key: str) -> None:
        """Queue the cleanup of every indexed version that none covers.

        A version left unpublished also becomes failed, so a sync of a revived connection
        indexes it again instead of publishing it without points. Its job is queued first:
        a pass that stops in between still finds the version unpublished.
        """
        versions = await self._control.connection_records.uncleaned_versions(
            tenant_id=tenant_id, connection_id=source_key
        )
        for version in versions:
            await self._control.reliability.enqueue_cleanup(
                document_id=version.document_id, document_version_id=version.document_version_id
            )
            if version.unpublished:
                await self._control.document_versions.transition(
                    version.document_version_id, DocumentVersionState.FAILED
                )

    async def _drain_cleanup(self, tenant_id: str, source_key: str) -> int:
        """Drain only outstanding work. A job another worker holds needs a later pass."""
        completed = 0
        while True:
            batch = await self._control.connection_records.unfinished_document_ids(
                tenant_id=tenant_id, connection_id=source_key, limit=_CLEANUP_BATCH
            )
            if not batch:
                return completed
            result = await self._cleanup.run_documents(
                tenant_id=tenant_id, document_ids=batch, limit=_CLEANUP_BATCH
            )
            if result.failed:
                raise ConnectionRemovalIncompleteError(
                    f"{result.failed} projection cleanups failed; removal will retry"
                )
            if result.claimed == 0:
                raise ConnectionRemovalIncompleteError("another worker claimed projection cleanup")
            completed += result.completed
