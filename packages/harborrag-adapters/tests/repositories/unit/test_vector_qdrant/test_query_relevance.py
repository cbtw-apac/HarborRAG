"""``relevance`` is measured dense similarity on every lane, or ``None``.

``score`` orders results; on the hybrid lane it is rank arithmetic whose top hit
sits near 1.0 whatever the match, and on the sparse lane a squashed BM25 value
that put off-topic runbooks at 0.95. Only cosine is a similarity a caller can compare
across queries, so it is the one number reported as relevance.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from harborrag_adapters.repositories.vector.qdrant import (
    collections as collections_module,
)
from harborrag_adapters.repositories.vector.qdrant import query as query_module
from harborrag_adapters.repositories.vector.qdrant import (
    repository as repository_module,
)
from harborrag_adapters.repositories.vector.qdrant.query_mapping import dense_similarity
from harborrag_adapters.repositories.vector.qdrant.repository import QdrantVectorRepository
from harborrag_core.indexing import VectorDistance
from harborrag_core.schemas.ids import TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.schemas.vector import (
    HybridSearchQuery,
    SparseSearchQuery,
    SparseVector,
    VectorIndexSpec,
    VectorSearchQuery,
)
from harborrag_core.security import AccessScope

from .fakes import ExtendedModels, FakeQdrantClient, FakeRawQdrant, make_config

pytestmark = pytest.mark.unit

SCOPE = AccessScope.whole_tenant(TenantId("tenant-a"))

_SPEC = VectorIndexSpec(
    index_name="docs",
    dimension=3,
    dense_vector_name="dense",
    sparse_vector_name="sparse",
)


class _IdScoringQdrant(FakeRawQdrant):
    """Answers a has-id dense query with the exact cosine of those points."""

    def __init__(self, exact: dict[str, float]) -> None:
        super().__init__()
        self.exact = exact

    async def query_points(self, **kwargs: object) -> SimpleNamespace:
        """Score a has-id query exactly, and serve any other query from the canned points."""
        query_filter = kwargs.get("query_filter")
        must = getattr(query_filter, "must", None) or []
        ids = [item for condition in must for item in getattr(condition, "has_id", [])]
        if not ids:
            return await super().query_points(**kwargs)
        self.query_calls.append(kwargs)
        return SimpleNamespace(
            points=[
                SimpleNamespace(id=item, score=self.exact[item], payload=None, vector=None)
                for item in ids
                if item in self.exact
            ]
        )


def _repository(
    monkeypatch: pytest.MonkeyPatch, raw: FakeRawQdrant
) -> tuple[QdrantVectorRepository, StorageOperationContext]:
    monkeypatch.setattr(repository_module, "qm", ExtendedModels)
    monkeypatch.setattr(collections_module, "qm", ExtendedModels)
    monkeypatch.setattr(query_module, "qm", ExtendedModels)
    repository = QdrantVectorRepository(
        make_config(),
        client=FakeQdrantClient(raw),  # type: ignore[arg-type]
    )
    context = StorageOperationContext.system(tenant_id="tenant-a")
    repository._specs[repository._queries.spec_key("docs", context)] = _SPEC
    return repository, context


def _point(identity: str, score: float) -> SimpleNamespace:
    return SimpleNamespace(id=identity, score=score, payload={}, vector=None)


def test_only_cosine_is_reported_as_a_similarity() -> None:
    """Only a cosine is reported as a similarity, clamped at zero.

    An opposite vector is no more relevant than an unrelated one, and a threshold runs from
    0 to 1.
    """
    assert dense_similarity(0.42, VectorDistance.COSINE) == pytest.approx(0.42)
    assert dense_similarity(-0.3, VectorDistance.COSINE) == 0.0
    assert dense_similarity(3.5, VectorDistance.DOT_PRODUCT) is None
    assert dense_similarity(0.2, VectorDistance.EUCLIDEAN) is None


@pytest.mark.asyncio
async def test_dense_relevance_is_the_cosine_not_the_rescaled_ranking_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dense lane reports the cosine itself as relevance, not the rescaled score.

    An unrelated text at cosine 0.414 ranks with ``(cos + 1) / 2``, which is 0.707, and
    reports 0.414 as its relevance.
    """
    raw = FakeRawQdrant()
    raw.points = [_point("unrelated", 0.414)]
    repository, context = _repository(monkeypatch, raw)

    [result] = await repository.search(
        VectorSearchQuery(index_name="docs", vector=[1.0, 0.0, 0.0], top_k=1),
        access=SCOPE,
        context=context,
    )

    assert result.score == pytest.approx(0.707)
    assert result.relevance == pytest.approx(0.414)


@pytest.mark.asyncio
async def test_the_sparse_lane_reports_no_relevance(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sparse hit has a rank score but no relevance.

    The squashed BM25 value still orders the lane, but it is not a similarity, so it is not
    reported as one.
    """
    raw = FakeRawQdrant()
    raw.points = [_point("keyword-heavy", 19.0)]
    repository, context = _repository(monkeypatch, raw)

    [result] = await repository.sparse_search(
        SparseSearchQuery(
            index_name="docs",
            sparse_vector=SparseVector(indices=[2], values=[1.0]),
            top_k=1,
        ),
        access=SCOPE,
        context=context,
    )

    assert result.score == pytest.approx(0.95)
    assert result.relevance is None


@pytest.mark.asyncio
async def test_hybrid_relevance_is_dense_similarity_even_for_sparse_only_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A strong keyword match does not lend a point a similarity it lacks.

    The point both lanes found takes its dense cosine, not the larger squashed BM25 value.
    The point only the sparse lane found is measured directly, by one extra dense call
    limited to that ID and without payload.
    """
    raw = _IdScoringQdrant(exact={"keyword-only": 0.12})
    raw.dense_points = [_point("both", 0.31)]
    raw.sparse_points = [_point("both", 40.0), _point("keyword-only", 25.0)]
    repository, context = _repository(monkeypatch, raw)

    results = await repository.hybrid_search(
        HybridSearchQuery(
            index_name="docs",
            vector=[1.0, 0.0, 0.0],
            sparse_vector=SparseVector(indices=[2], values=[1.0]),
            dense_weight=0.7,
            top_k=3,
        ),
        access=SCOPE,
        context=context,
    )

    by_id = {result.id: result for result in results}
    assert by_id["both"].score > 0.6
    assert by_id["both"].relevance == pytest.approx(0.31)
    assert by_id["keyword-only"].relevance == pytest.approx(0.12)
    measuring = raw.query_calls[-1]
    assert measuring["using"] == "dense"
    assert measuring["limit"] == 1
    assert measuring["with_payload"] is False


@pytest.mark.asyncio
async def test_hybrid_skips_the_measuring_call_when_dense_scored_every_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the dense lane scored every hit, no measuring call is made."""
    raw = FakeRawQdrant()
    raw.dense_points = [_point("a", 0.5), _point("b", 0.4)]
    raw.sparse_points = [_point("b", 3.0)]
    repository, context = _repository(monkeypatch, raw)

    await repository.hybrid_search(
        HybridSearchQuery(
            index_name="docs",
            vector=[1.0, 0.0, 0.0],
            sparse_vector=SparseVector(indices=[2], values=[1.0]),
            top_k=2,
        ),
        access=SCOPE,
        context=context,
    )

    assert [call["using"] for call in raw.query_calls] == ["dense", "sparse"]
