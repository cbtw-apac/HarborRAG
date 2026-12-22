"""Removing one connection's documents from every store."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from harborrag_adapters.repositories.database.ingestion_control.connection_records import (
    UnfinishedCleanupError,
)
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupBatch
from harborrag_runtime.ingestion.maintenance.connection_removal import (
    ConnectionRemovalIncompleteError,
    ConnectionRemovalService,
)

pytestmark = pytest.mark.unit


def _service(
    *, cleanup_batches: list[ProjectionCleanupBatch]
) -> tuple[ConnectionRemovalService, SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    records = SimpleNamespace(
        active_document_ids=AsyncMock(return_value=["doc-1", "doc-2"]),
        unfinished_document_ids=AsyncMock(
            side_effect=[["doc-1", "doc-2"] for _ in cleanup_batches] + [[]]
        ),
        source_scope_ids=AsyncMock(return_value=["scope-a", "scope-b"]),
        uncleaned_versions=AsyncMock(return_value=[]),
        purge=AsyncMock(),
    )
    control = SimpleNamespace(
        connection_records=records, publisher=SimpleNamespace(retire_removed=AsyncMock())
    )
    cleanup = SimpleNamespace(run_documents=AsyncMock(side_effect=cleanup_batches))
    graph = SimpleNamespace(delete_source_scope=AsyncMock())
    service = ConnectionRemovalService(
        control=cast(Any, control), cleanup=cast(Any, cleanup), graph=cast(Any, graph)
    )
    return service, control, cleanup, graph


@pytest.mark.asyncio
async def test_removal_retires_cleans_drops_scopes_and_purges_on_request() -> None:
    """A removal retires, cleans, drops the graph scopes, then purges when asked."""
    service, control, cleanup, graph = _service(
        cleanup_batches=[ProjectionCleanupBatch(2, 2, 0, 0)]
    )

    summary = await service.remove(tenant_id="acme", source_key="demo/tickets", purge=True)

    assert (summary.documents_retired, summary.cleanup_completed, summary.source_scopes) == (
        2,
        2,
        2,
    )
    assert {
        call.kwargs["document_id"] for call in control.publisher.retire_removed.await_args_list
    } == {
        "doc-1",
        "doc-2",
    }
    assert cleanup.run_documents.await_args.kwargs["document_ids"] == ["doc-1", "doc-2"]
    assert [call.args[0] for call in graph.delete_source_scope.await_args_list] == [
        "scope-a",
        "scope-b",
    ]
    control.connection_records.purge.assert_awaited_once_with(
        tenant_id="acme", connection_id="demo/tickets"
    )


@pytest.mark.asyncio
async def test_a_failed_cleanup_stops_before_the_purge_so_the_removal_can_run_again() -> None:
    """A failed cleanup raises before the graph scopes or the rows are touched."""
    service, control, _, graph = _service(cleanup_batches=[ProjectionCleanupBatch(2, 1, 0, 1)])

    with pytest.raises(ConnectionRemovalIncompleteError):
        await service.remove(tenant_id="acme", source_key="demo/tickets", purge=True)

    graph.delete_source_scope.assert_not_awaited()
    control.connection_records.purge.assert_not_awaited()


@pytest.mark.asyncio
async def test_removal_drains_multiple_batches_without_purging_history() -> None:
    """Requery outstanding work until empty, including documents retired in a prior pass."""
    service, control, cleanup, _ = _service(
        cleanup_batches=[ProjectionCleanupBatch(1, 1, 0, 0), ProjectionCleanupBatch(1, 1, 0, 0)]
    )
    records = control.connection_records
    records.active_document_ids.return_value = []
    records.unfinished_document_ids.side_effect = [["retired-a"], ["retired-b"], []]

    summary = await service.remove(tenant_id="acme", source_key="demo/tickets")

    assert summary.cleanup_completed == 2 and not summary.purged
    assert [call.kwargs["document_ids"] for call in cleanup.run_documents.await_args_list] == [
        ["retired-a"],
        ["retired-b"],
    ]
    records.purge.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_reopened_at_purge_requires_retry() -> None:
    """A job reopened between the last batch and the transaction blocks removal."""
    service, control, cleanup, _ = _service(cleanup_batches=[])
    control.connection_records.active_document_ids.return_value = []
    control.connection_records.purge.side_effect = UnfinishedCleanupError("pending")
    with pytest.raises(ConnectionRemovalIncompleteError) as failed:
        await service.remove(tenant_id="acme", source_key="demo/tickets", purge=True)
    assert isinstance(failed.value.__cause__, UnfinishedCleanupError)
    cleanup.run_documents.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_retried_removal_runs_the_cleanup_the_failed_pass_left_before_purging() -> None:
    """A second pass runs the failed cleanup of documents an earlier pass retired.

    The first pass retired both documents, so none is active any more, yet their cleanup
    jobs still hold the points. The purge waits for them, and a cleanup that fails again
    stops the purge again.

    Mutants killed: the cleanup run only for the documents this pass retired, which purges
    the rows on a retry and leaves the points for good; a retry that purges although the
    cleanup failed again.
    """
    service, control, cleanup, _ = _service(
        cleanup_batches=[
            ProjectionCleanupBatch(2, 1, 0, 1),
            ProjectionCleanupBatch(1, 0, 0, 1),
            ProjectionCleanupBatch(1, 1, 0, 0),
        ]
    )
    with pytest.raises(ConnectionRemovalIncompleteError):
        await service.remove(tenant_id="acme", source_key="demo/tickets", purge=True)
    control.connection_records.active_document_ids.return_value = []

    with pytest.raises(ConnectionRemovalIncompleteError):
        await service.remove(tenant_id="acme", source_key="demo/tickets", purge=True)
    control.connection_records.purge.assert_not_awaited()
    summary = await service.remove(tenant_id="acme", source_key="demo/tickets", purge=True)

    assert summary.documents_retired == 0
    assert summary.cleanup_completed == 1
    assert [call.kwargs["document_ids"] for call in cleanup.run_documents.await_args_list] == [
        ["doc-1", "doc-2"]
    ] * 3
    control.connection_records.purge.assert_awaited_once_with(
        tenant_id="acme", connection_id="demo/tickets"
    )
