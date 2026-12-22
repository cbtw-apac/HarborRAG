"""Qdrant query executor: collection names, spec loading, searches, scans and facets."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from harborrag_adapters.repositories.errors import (
    HarborStorageNotFoundError,
    HarborStorageValidationError,
    HarborVectorDimensionError,
)
from harborrag_adapters.repositories.vector.qdrant import query as query_module
from harborrag_adapters.repositories.vector.qdrant.mapping import QdrantMapper
from harborrag_adapters.repositories.vector.qdrant.query import QdrantQueryExecutor
from harborrag_core.schemas.ids import TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.schemas.vector import VectorDistance, VectorIndexSpec, VectorSearchQuery
from harborrag_core.security import AccessScope

from .fakes import ExtendedRawQdrant, FakeQdrantClient, FakeRawQdrant, make_config

pytestmark = pytest.mark.unit

SCOPE = AccessScope.whole_tenant(TenantId("tenant-a"))


def test_collection_name_is_readable_and_tenant_scoped() -> None:
    """A physical collection name joins the tenant and the logical index."""
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(FakeRawQdrant()),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    assert (
        executor.collection_name(
            "routes",
            StorageOperationContext.system(tenant_id="DEFAULT"),
        )
        == "harborrag_DEFAULT_routes"
    )
    assert (
        executor.collection_name(
            "evidence",
            StorageOperationContext.system(tenant_id="tenant-a"),
        )
        == "harborrag_tenant-a_evidence"
    )


def test_collection_name_rejects_unsafe_tenant_identifiers() -> None:
    """A tenant ID with characters unsafe in a collection name is refused."""
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(FakeRawQdrant()),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    with pytest.raises(HarborStorageValidationError, match="Qdrant tenant name"):
        executor.collection_name(
            "routes",
            StorageOperationContext.system(tenant_id="tenant/name"),
        )


@pytest.mark.asyncio
async def test_collection_spec_is_loaded_from_qdrant_on_cache_miss() -> None:
    """An uncached spec is read from Qdrant and then cached."""
    raw = FakeRawQdrant()
    specs: dict[tuple[str, str], VectorIndexSpec] = {}
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs=specs,
    )
    context = StorageOperationContext.system(tenant_id="tenant-a")

    spec = await executor.require_spec("docs", context)

    assert spec.dimension == 3
    assert spec.distance == VectorDistance.COSINE
    assert specs[executor.spec_key("docs", context)] is spec


@pytest.mark.asyncio
async def test_threshold_search_pages_past_previous_heuristic_cap() -> None:
    """A thresholded search pages as deep as the requested offset needs."""
    raw = FakeRawQdrant()
    raw.points = [
        SimpleNamespace(
            id=f"point-{index}",
            score=1.0,
            payload={},
            vector=None,
        )
        for index in range(250)
    ]
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )
    executor._specs[executor.spec_key("docs", context)] = VectorIndexSpec(
        index_name="docs", dimension=3
    )
    query = VectorSearchQuery(
        index_name="docs",
        vector=[1.0, 0.0, 0.0],
        top_k=5,
        offset=150,
        score_threshold=0.9,
    )

    results = await executor.search(query, access=SCOPE, context=context)

    assert [result.id for result in results] == [
        "point-150",
        "point-151",
        "point-152",
        "point-153",
        "point-154",
    ]
    assert [call["offset"] for call in raw.query_calls] == [0, 100]


def test_query_executor_requires_qm_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the Qdrant client installed the executor cannot be built."""
    raw = FakeRawQdrant()
    monkeypatch.setattr(query_module, "qm", None)
    with pytest.raises(ImportError):
        QdrantQueryExecutor(
            client=FakeQdrantClient(raw),  # type: ignore[arg-type]
            config=make_config(),
            specs={},
        )


@pytest.mark.asyncio
async def test_get_uses_provider_ids_inside_the_tenant_collection() -> None:
    """A read by ID returns the stored points of the tenant's collection."""
    raw = ExtendedRawQdrant()
    context = StorageOperationContext.system(tenant_id="tenant-a")
    raw.retrieve_records = [
        SimpleNamespace(
            id="p1",
            payload={"field": "x"},
            vector=[1.0, 0.0, 0.0],
        ),
        SimpleNamespace(
            id="p3",
            payload={},
            vector=[0.0, 0.0, 0.0],
        ),
    ]
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    points = await executor.get("docs", ["point-1", "point-3"], context=context)

    assert [point.id for point in points] == ["p1", "p3"]
    assert points[0].payload == {"field": "x"}
    assert points[1].vector == [0.0, 0.0, 0.0]


@pytest.mark.asyncio
async def test_scan_returns_page_with_stringified_next_cursor() -> None:
    """A scan page carries the provider's next offset as a string cursor."""
    raw = ExtendedRawQdrant()
    context = StorageOperationContext.system(tenant_id="tenant-a")
    raw.scroll_records = [
        SimpleNamespace(
            id="p1",
            payload={},
            vector=[1.0, 0.0, 0.0],
        )
    ]
    raw.scroll_next_offset = "cursor-2"
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    page = await executor.scan("docs", limit=10, cursor=None, context=context)

    assert [point.id for point in page.records] == ["p1"]
    assert page.next_cursor == "cursor-2"


@pytest.mark.asyncio
async def test_scan_returns_none_cursor_when_provider_is_exhausted() -> None:
    """An exhausted scan returns no cursor."""
    raw = ExtendedRawQdrant()
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    page = await executor.scan("docs", limit=10, cursor=None, context=context)

    assert page.records == []
    assert page.next_cursor is None


@pytest.mark.asyncio
async def test_search_without_threshold_uses_a_single_query_points_call() -> None:
    """Without a threshold a search is one query of exactly ``top_k`` points."""
    raw = FakeRawQdrant()
    raw.points = [
        SimpleNamespace(
            id=f"point-{i}",
            score=0.9,
            payload={},
            vector=None,
        )
        for i in range(3)
    ]
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )
    executor._specs[executor.spec_key("docs", context)] = VectorIndexSpec(
        index_name="docs", dimension=3
    )
    query = VectorSearchQuery(index_name="docs", vector=[1.0, 0.0, 0.0], top_k=3)

    results = await executor.search(query, access=SCOPE, context=context)

    assert [result.id for result in results] == ["point-0", "point-1", "point-2"]
    assert len(raw.query_calls) == 1
    assert raw.query_calls[0]["limit"] == 3
    assert raw.query_calls[0]["offset"] == 0


@pytest.mark.asyncio
async def test_threshold_search_stops_when_provider_returns_no_points() -> None:
    """A thresholded search stops at the first empty page."""
    raw = FakeRawQdrant()
    raw.points = []
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )
    executor._specs[executor.spec_key("docs", context)] = VectorIndexSpec(
        index_name="docs", dimension=3
    )
    query = VectorSearchQuery(
        index_name="docs", vector=[1.0, 0.0, 0.0], top_k=5, score_threshold=0.5
    )

    results = await executor.search(query, access=SCOPE, context=context)

    assert results == []
    assert len(raw.query_calls) == 1


@pytest.mark.asyncio
async def test_threshold_search_skips_results_below_threshold() -> None:
    """Hits below the normalized threshold are left out."""
    raw = FakeRawQdrant()
    raw.points = [
        SimpleNamespace(id="high", score=1.0, payload={}, vector=None),
        SimpleNamespace(id="low", score=-1.0, payload={}, vector=None),
    ]
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )
    executor._specs[executor.spec_key("docs", context)] = VectorIndexSpec(
        index_name="docs", dimension=3, distance=VectorDistance.COSINE
    )
    query = VectorSearchQuery(
        index_name="docs", vector=[1.0, 0.0, 0.0], top_k=5, score_threshold=0.9
    )

    results = await executor.search(query, access=SCOPE, context=context)

    assert [result.id for result in results] == ["high"]


@pytest.mark.asyncio
async def test_threshold_search_stops_at_the_first_point_below_the_threshold() -> None:
    """Qdrant returns points best first, so the first one below the threshold proves
    every later one is below it too; paging on would scan the whole collection."""
    raw = FakeRawQdrant()
    raw.points = [SimpleNamespace(id="match", score=1.0, payload={}, vector=None)] + [
        SimpleNamespace(id=f"miss-{index}", score=-1.0, payload={}, vector=None)
        for index in range(299)
    ]
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )
    executor._specs[executor.spec_key("docs", context)] = VectorIndexSpec(
        index_name="docs", dimension=3, distance=VectorDistance.COSINE
    )
    query = VectorSearchQuery(
        index_name="docs", vector=[1.0, 0.0, 0.0], top_k=5, score_threshold=0.9
    )

    results = await executor.search(query, access=SCOPE, context=context)

    assert [result.id for result in results] == ["match"]
    assert len(raw.query_calls) == 1


@pytest.mark.parametrize(
    ("distance", "best_first_raw_scores"),
    [
        (VectorDistance.COSINE, [0.9, 0.1, -0.5]),
        (VectorDistance.DOT_PRODUCT, [12.0, 0.0, -3.0]),
        (VectorDistance.EUCLIDEAN, [0.1, 1.0, 5.0]),
        (VectorDistance.MANHATTAN, [0.1, 1.0, 5.0]),
    ],
)
def test_normalized_scores_keep_qdrants_best_first_order(
    distance: VectorDistance, best_first_raw_scores: list[float]
) -> None:
    """The threshold search stops at its first miss only because of this order."""
    normalized = [QdrantMapper.normalize_score(raw, distance) for raw in best_first_raw_scores]

    assert normalized == sorted(normalized, reverse=True)


@pytest.mark.asyncio
async def test_require_spec_raises_not_found_when_collection_missing() -> None:
    """A missing collection raises not-found, never an empty spec."""
    raw = FakeRawQdrant()
    raw.exists = False
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    with pytest.raises(HarborStorageNotFoundError):
        await executor.require_spec("docs", context)


@pytest.mark.asyncio
async def test_require_spec_loads_named_dense_and_sparse_collection() -> None:
    """A collection with named dense and sparse lanes loads both names."""
    raw = ExtendedRawQdrant()
    raw.named_vectors = True
    raw.sparse_vectors = True
    context = StorageOperationContext.system(tenant_id="tenant-a")
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    spec = await executor.require_spec("docs", context)

    assert spec.dense_vector_name == "dense"
    assert spec.sparse_vector_name == "sparse"
    assert spec.sparse_idf is True


def test_assert_dimension_rejects_mismatched_vector_length() -> None:
    """A vector of the wrong width is refused."""
    raw = FakeRawQdrant()
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )
    spec = VectorIndexSpec(index_name="docs", dimension=3)

    with pytest.raises(HarborVectorDimensionError):
        executor.assert_dimension(spec, [1.0, 0.0])


@pytest.mark.asyncio
async def test_distinct_values_is_an_exact_facet_on_the_tenant_collection() -> None:
    """Used as a filter afterwards, so an approximate facet could drop a match."""

    class FacetingRaw(FakeRawQdrant):
        def __init__(self) -> None:
            super().__init__()
            self.facets: list[dict[str, object]] = []

        async def facet(self, **kwargs: object) -> object:
            self.facets.append(kwargs)
            return SimpleNamespace(
                hits=[
                    SimpleNamespace(value="jira://DEMO/DEMO-1", count=4),
                    SimpleNamespace(value="jira://DEMO/DEMO-2", count=1),
                ]
            )

    raw = FacetingRaw()
    executor = QdrantQueryExecutor(
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
        config=make_config(),
        specs={},
    )

    values = await executor.distinct_values(
        "docs",
        "source_item_id",
        limit=11,
        access=SCOPE,
        context=StorageOperationContext.system(tenant_id="tenant-a"),
    )

    assert values == ("jira://DEMO/DEMO-1", "jira://DEMO/DEMO-2")
    [call] = raw.facets
    assert call["collection_name"] == "harborrag_tenant-a_docs"
    assert call["key"] == "source_item_id"
    assert call["limit"] == 11
    assert call["exact"] is True
