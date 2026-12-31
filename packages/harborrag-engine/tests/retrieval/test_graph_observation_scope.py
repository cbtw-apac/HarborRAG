"""Graph observation walks only under the scope ``graph_access_scope`` resolves."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.indexing import VectorSearchResult
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.security import AccessContext
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.retrieval.service.graph_observation import GraphObserver
from harborrag_engine.testing.retrieval_fakes import FakeGraphRepository, reader_access

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CANDIDATE = VectorSearchResult(
    id="point-1", score=0.9, raw_score=0.9, payload={"chunk_id": "chunk-1"}
)
CONTEXT = StorageOperationContext.for_access(reader_access())
"""A reader whose grants cover the whole tenant."""


class _Authorizer:
    """Reader permissions that admit one document of one source scope."""

    async def allowed_document_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """Return the one readable document."""
        del tenant_id, access, limit
        return ("document-1",)

    async def allowed_source_scope_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """Return the one readable source scope."""
        del tenant_id, access, limit
        return ("scope-1",)

    async def authorized_document_ids(
        self, tenant_id: str, document_ids: tuple[str, ...], *, access: AccessContext
    ) -> set[str]:
        """Return the requested documents that are readable."""
        del tenant_id, access
        return set(document_ids) & {"document-1"}

    async def authorized_source_scope_ids(
        self, tenant_id: str, source_scope_ids: tuple[str, ...], *, access: AccessContext
    ) -> set[str]:
        """Return the requested source scopes that are readable."""
        del tenant_id, access
        return set(source_scope_ids) & {"scope-1"}


@pytest.mark.asyncio
async def test_observation_without_a_scope_is_refused_before_any_walk() -> None:
    """Kills a walk sent with no scope, or a refusal swallowed into an empty observation."""
    graph = FakeGraphRepository()

    with pytest.raises(HarborAccessFilterRequiredError):
        await GraphObserver(graph).observe((CANDIDATE,), context=CONTEXT, request_id="request-1")

    assert graph.queries == []


@pytest.mark.asyncio
async def test_observation_walks_under_the_resolved_scope() -> None:
    """Kills a walk under any scope other than the one ``graph_access_scope`` resolves."""
    graph = FakeGraphRepository()

    await GraphObserver(graph, _Authorizer()).observe(
        (CANDIDATE,), context=CONTEXT, request_id="request-1"
    )

    [(node_key, options)] = graph.queries
    assert node_key == "chunk-1"
    assert options["access_scope"] == GraphAccessScope(
        document_ids=("document-1",), source_scope_ids=("scope-1",)
    )


class _NothingReadable(_Authorizer):
    """Reader permissions without a single readable snapshot."""

    async def allowed_document_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """Return no document."""
        del tenant_id, access, limit
        return ()

    async def allowed_source_scope_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """Return no source scope."""
        del tenant_id, access, limit
        return ()


@pytest.mark.asyncio
async def test_a_whole_tenant_reader_without_a_readable_snapshot_walks_an_empty_scope() -> None:
    """A whole-tenant scope alone opens nothing in the graph: the walk reads nothing.

    Kills the old tenant-wide branch kept in ``graph_access_scope`` under a scope predicate,
    such as ``access.scope.coverage is ScopeCoverage.TENANT``, which would hand the walk
    the whole tenant instead of the reader's allowlists.
    """
    graph = FakeGraphRepository()

    await GraphObserver(graph, _NothingReadable()).observe(
        (CANDIDATE,), context=CONTEXT, request_id="request-1"
    )

    [(_, options)] = graph.queries
    assert options["access_scope"] == GraphAccessScope()
    assert options["access_scope"].tenant_visible is False
