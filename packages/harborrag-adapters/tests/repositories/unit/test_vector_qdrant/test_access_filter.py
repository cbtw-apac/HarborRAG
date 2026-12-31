"""Every Qdrant read carries the caller's scope, and an unscoped read reaches no Qdrant call."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import pytest

from harborrag_adapters.repositories.vector.qdrant.repository import QdrantVectorRepository
from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.indexing import (
    HybridSearchQuery,
    SparseSearchQuery,
    SparseVector,
    VectorAccess,
    VectorFilter,
    VectorFilterCondition,
    VectorSearchQuery,
)
from harborrag_core.ingestion.labels import LABEL_PROJECT_KEY, LABEL_TENANT_KEY
from harborrag_core.schemas.ids import ProjectId, TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security import AccessContext, AccessScope, ScopeCoverage

from .fakes import (
    ExtendedRawQdrant,
    FakeQdrantClient,
    FieldCondition,
    Filter,
    HasIdCondition,
    MatchAny,
    MatchValue,
    make_config,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("tenant-a")
INDEX = "evidence"
SCOPE = AccessScope(
    tenant_id=TENANT,
    coverage=ScopeCoverage.PARTIAL,
    project_ids=frozenset({ProjectId("project-one")}),
)
CONTEXT = StorageOperationContext.for_access(
    AccessContext(principal_id="user:usr_x", tenant_id=TENANT, scope=SCOPE)
)
USER_FILTER = VectorFilter(must=[VectorFilterCondition(field="kind", value="note")])
DENSE = [1.0, 0.0, 0.0]
SPARSE = SparseVector(indices=[2, 7], values=[0.4, 1.2])

type Read = Callable[[QdrantVectorRepository, VectorAccess], Awaitable[object]]
"""One read method of the repository, called with the access to test."""


def _scope_filter(user_filter: Filter | None = None) -> Filter:
    """Return the Qdrant filter of ``SCOPE``, with the user's own filter nested under it."""
    must: list[object] = [
        FieldCondition(key=LABEL_TENANT_KEY, match=MatchValue(value=str(TENANT))),
        Filter(
            must=None,
            should=[FieldCondition(key=LABEL_PROJECT_KEY, match=MatchAny(any=["project-one"]))],
            must_not=None,
        ),
    ]
    if user_filter is not None:
        must.append(user_filter)
    return Filter(must=must, should=None, must_not=None)


def _user_filter() -> Filter:
    """Return ``USER_FILTER`` as the fake Qdrant models build it."""
    return Filter(
        must=[FieldCondition(key="kind", match=MatchValue(value="note"))],
        should=None,
        must_not=None,
    )


def _point(identity: str, score: float) -> SimpleNamespace:
    """Return a Qdrant point with an empty payload."""
    return SimpleNamespace(id=identity, score=score, payload={}, vector=None)


def _repository(*, named: bool) -> tuple[QdrantVectorRepository, ExtendedRawQdrant]:
    """Return a repository on a fake Qdrant, whose collection has named lanes when ``named``."""
    raw = ExtendedRawQdrant()
    raw.named_vectors = named
    raw.sparse_vectors = named
    repository = QdrantVectorRepository(make_config(), client=FakeQdrantClient(raw))  # type: ignore[arg-type]  # structural double
    return repository, raw


@pytest.mark.asyncio
async def test_hybrid_puts_the_scope_on_dense_sparse_and_relevance_calls() -> None:
    """Both fused lanes and the relevance read of a sparse-only hit carry the scope.

    Mutants killed: the filter dropped from the sparse call; ``_dense_similarity`` filtered by
    ``HasIdCondition`` only, as before.
    """
    repository, raw = _repository(named=True)
    raw.dense_points = [_point("dense-only", 0.9), _point("both", 0.8)]
    raw.sparse_points = [_point("both", 5.0), _point("sparse-only", 4.0)]

    await repository.hybrid_search(
        HybridSearchQuery(index_name=INDEX, vector=DENSE, sparse_vector=SPARSE, top_k=3),
        access=SCOPE,
        context=CONTEXT,
    )

    dense, sparse, relevance = raw.query_calls
    assert (dense["using"], sparse["using"], relevance["using"]) == ("dense", "sparse", "dense")
    assert dense["query_filter"] == _scope_filter()
    assert sparse["query_filter"] == _scope_filter()
    assert relevance["query_filter"] == Filter(
        must=[HasIdCondition(has_id=["sparse-only"]), _scope_filter()]
    )


@pytest.mark.asyncio
async def test_dense_search_pages_with_the_scope_when_thresholded() -> None:
    """Every page a thresholded dense search reads carries the scope and the user filter.

    Mutant killed: the paged ``_query_points`` call built from the user filter alone.
    """
    repository, raw = _repository(named=False)
    raw.points = [_point(f"point-{index}", 1.0) for index in range(150)]

    results = await repository.search(
        VectorSearchQuery(
            index_name=INDEX,
            vector=DENSE,
            top_k=5,
            offset=100,
            score_threshold=0.9,
            filters=USER_FILTER,
        ),
        access=SCOPE,
        context=CONTEXT,
    )

    assert [result.id for result in results] == [f"point-{index}" for index in range(100, 105)]
    assert [call["offset"] for call in raw.query_calls] == [0, 100]
    assert [call["query_filter"] for call in raw.query_calls] == [_scope_filter(_user_filter())] * 2


@pytest.mark.asyncio
async def test_sparse_search_and_distinct_values_carry_the_scope() -> None:
    """The sparse search and the distinct-values facet both carry the scope.

    Mutants killed: either read built from the user filter alone.
    """
    repository, raw = _repository(named=True)
    raw.points = [_point("hit", 3.0)]

    await repository.sparse_search(
        SparseSearchQuery(index_name=INDEX, sparse_vector=SPARSE, top_k=2, filters=USER_FILTER),
        access=SCOPE,
        context=CONTEXT,
    )
    await repository.distinct_values(
        INDEX, "source_item_id", filters=USER_FILTER, limit=11, access=SCOPE, context=CONTEXT
    )

    [sparse] = raw.query_calls
    [facet] = raw.facet_calls
    assert sparse["query_filter"] == _scope_filter(_user_filter())
    assert facet["facet_filter"] == _scope_filter(_user_filter())


async def _search(repository: QdrantVectorRepository, access: VectorAccess) -> object:
    """Run a dense search of the evidence index."""
    return await repository.search(
        VectorSearchQuery(index_name=INDEX, vector=DENSE), access=access, context=CONTEXT
    )


async def _sparse_search(repository: QdrantVectorRepository, access: VectorAccess) -> object:
    """Run a sparse search of the evidence index."""
    return await repository.sparse_search(
        SparseSearchQuery(index_name=INDEX, sparse_vector=SPARSE), access=access, context=CONTEXT
    )


async def _hybrid_search(repository: QdrantVectorRepository, access: VectorAccess) -> object:
    """Run a hybrid search of the evidence index."""
    return await repository.hybrid_search(
        HybridSearchQuery(index_name=INDEX, vector=DENSE, sparse_vector=SPARSE),
        access=access,
        context=CONTEXT,
    )


async def _distinct_values(repository: QdrantVectorRepository, access: VectorAccess) -> object:
    """List the distinct source items of the evidence index."""
    return await repository.distinct_values(
        INDEX, "source_item_id", limit=10, access=access, context=CONTEXT
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(_search, id="search"),
        pytest.param(_sparse_search, id="sparse_search"),
        pytest.param(_hybrid_search, id="hybrid_search"),
        pytest.param(_distinct_values, id="distinct_values"),
    ],
)
async def test_unscoped_call_refused_before_any_qdrant_io(read: Read) -> None:
    """A read without a scope is refused before the collection lookup or the query.

    The collection spec is not cached, so a check placed after ``require_spec`` would first
    call ``collection_exists`` and ``get_collection``.

    Mutant killed: the check placed after ``require_spec``.
    """
    repository, raw = _repository(named=True)

    with pytest.raises(HarborAccessFilterRequiredError):
        await read(repository, None)  # type: ignore[arg-type]  # the refusal under test

    assert raw.schema_reads == []
    assert raw.query_calls == []
    assert raw.facet_calls == []
