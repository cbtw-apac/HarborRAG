"""Retrieval returns active payload content, revalidates late, and closes what it owns."""

from __future__ import annotations

from dataclasses import replace

import pytest
from graph_lane_skips import GRAPH_LANES_CLOSED

from harborrag_core.domain.validation import MAX_TENANT_ID_LENGTH
from harborrag_engine.retrieval import RetrievalLane
from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.testing.retrieval_fakes import (
    FailingGraphRepository,
    FakeChunkReader,
    FakeEmbedClient,
    FakeGraphRepository,
    FakeVectorRepository,
    MixedVectorRepository,
    SupersedingAccessStore,
    fake_access_store,
    fake_document,
    reader_access,
)
from harborrag_engine.testing.retrieval_fakes import (
    policy as _policy,
)
from harborrag_engine.testing.retrieval_fakes import (
    resources as _resources,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_hybrid_retrieval_returns_vector_payload_content() -> None:
    """Flat hybrid retrieval serves the payload text and embeds the query as sensitive data.

    The query is a caller's question, so its embedding is marked sensitive and never cached.
    The passage text comes from the vector payload, with no chunk-reader read.

    Mutants killed: the query embedding made cacheable, or not marked sensitive; the passage
    loaded through the chunk reader.
    """
    embed = FakeEmbedClient()
    vectors = FakeVectorRepository()
    chunks = FakeChunkReader()
    service = RuntimeRetrievalService(
        resources=_resources(embed=embed, vectors=vectors, chunks=chunks),
        policy=_policy(),
    )

    report = await service.retrieve(
        "release acceptance", tenant_id="tenant-1", top_k=2, access=reader_access()
    )

    assert [result.id for result in report.results] == ["chunk-1"]
    assert report.results[0].text == "The activity timeout is 30 seconds."
    assert report.lane == RetrievalLane.HYBRID
    assert report.diagnostics.candidate_hits == 1
    assert report.diagnostics.stale_candidates == 0
    assert embed.requests[0].sensitive is True
    assert embed.requests[0].cacheable is False
    assert len(vectors.hybrid_queries) == 1
    assert chunks.references == []


@GRAPH_LANES_CLOSED
@pytest.mark.asyncio
async def test_hybrid_retrieval_observes_the_graph_around_the_result() -> None:
    """Graph observation walks from the chunk of the returned passage."""
    graph = FakeGraphRepository()
    service = RuntimeRetrievalService(resources=_resources(graph=graph), policy=_policy())

    await service.retrieve(
        "release acceptance",
        tenant_id="tenant-1",
        top_k=2,
        options=RetrievalOptions(observe_graph=True),
        access=reader_access(),
    )

    assert len(graph.queries) == 1
    assert graph.queries[0][0] == "chunk-1"


@pytest.mark.asyncio
async def test_sparse_retrieval_does_not_call_dense_encoder() -> None:
    """The sparse lane embeds nothing and sends only a sparse query, with no filter."""
    embed = FakeEmbedClient()
    vectors = FakeVectorRepository()
    service = RuntimeRetrievalService(
        resources=_resources(embed=embed, vectors=vectors),
        policy=_policy(),
    )

    report = await service.retrieve(
        "HARBOR-42",
        tenant_id="tenant-1",
        top_k=1,
        options=RetrievalOptions(
            lane=RetrievalLane.SPARSE,
            observe_graph=False,
        ),
        access=reader_access(),
    )

    assert [result.id for result in report.results] == ["chunk-1"]
    assert not embed.requests
    assert not vectors.dense_queries
    assert not vectors.hybrid_queries
    assert len(vectors.sparse_queries) == 1
    assert all(query.filters is None for query, _ in vectors.sparse_queries)


@pytest.mark.asyncio
async def test_the_longest_allowed_tenant_id_can_search() -> None:
    """Search has no tenant length rule of its own beside the one tenant ID rule."""
    tenant = "t" * MAX_TENANT_ID_LENGTH
    document = fake_document("document-1", "version-1")
    store = fake_access_store()
    store.put_document(replace(document, labels=replace(document.labels, tenant_id=tenant)))
    service = RuntimeRetrievalService(
        resources=_resources(access=AccessService(store, AccessServiceOptions(environment="dev"))),
        policy=_policy(),
    )

    report = await service.retrieve("release", tenant_id=tenant, access=reader_access(tenant))

    assert [result.id for result in report.results] == ["chunk-1"]


@pytest.mark.asyncio
async def test_malformed_candidate_is_skipped_without_losing_valid_results() -> None:
    """A candidate without content is counted as malformed and the valid one still returns."""
    service = RuntimeRetrievalService(
        resources=_resources(vectors=MixedVectorRepository()),
        policy=_policy(),
    )

    report = await service.retrieve("release", tenant_id="tenant-1", access=reader_access())

    assert [result.id for result in report.results] == ["chunk-1"]
    assert report.diagnostics.malformed_candidates == 1


@pytest.mark.asyncio
async def test_revalidates_candidates_after_evidence_loading() -> None:
    """A version that went stale after the search is dropped at the final check."""
    store = SupersedingAccessStore([fake_document("document-1", "version-2")])
    store.put_document(fake_document("document-1", "version-1"))
    service = RuntimeRetrievalService(
        resources=_resources(access=AccessService(store, AccessServiceOptions(environment="dev"))),
        policy=_policy(),
    )

    report = await service.retrieve(
        "release", tenant_id="tenant-1", top_k=1, access=reader_access()
    )

    assert report.results == ()
    assert report.diagnostics.stale_candidates == 1
    assert store.calls["document_facts"] == 2


@GRAPH_LANES_CLOSED
@pytest.mark.asyncio
async def test_optional_graph_observation_failure_does_not_fail_retrieval() -> None:
    """A failing graph observation leaves the passages and reports an empty graph."""
    service = RuntimeRetrievalService(
        resources=_resources(graph=FailingGraphRepository()),
        policy=_policy(),
    )

    report = await service.retrieve(
        "release",
        tenant_id="tenant-1",
        options=RetrievalOptions(observe_graph=True),
        access=reader_access(),
    )

    assert [result.id for result in report.results] == ["chunk-1"]
    assert report.diagnostics.graph_nodes == 0
    assert report.diagnostics.graph_relations == 0


@pytest.mark.asyncio
async def test_retrieval_closes_owned_resources_once() -> None:
    """A second ``aclose`` after a successful one closes nothing again."""
    closed: list[str] = []

    async def close() -> None:
        closed.append("closed")

    service = RuntimeRetrievalService(
        resources=_resources(),
        policy=_policy(),
        close_resources=(close,),
    )

    await service.aclose()
    await service.aclose()

    assert closed == ["closed"]


@pytest.mark.asyncio
async def test_retrieval_attempts_every_close_and_allows_retry_after_failure() -> None:
    """Every close runs despite a failure, and a retry closes everything again."""
    closed: list[str] = []
    attempts = 0

    async def flaky() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary close failure")
        closed.append("flaky")

    async def healthy() -> None:
        closed.append("healthy")

    service = RuntimeRetrievalService(
        resources=_resources(),
        policy=_policy(),
        close_resources=(healthy, flaky),
    )

    with pytest.raises(ExceptionGroup):
        await service.aclose()
    assert closed == ["healthy"]

    await service.aclose()
    assert closed == ["healthy", "flaky", "healthy"]


@pytest.mark.parametrize(
    ("query", "tenant_id", "top_k"),
    [
        ("", "tenant", 1),
        ("query", "", 1),
        ("query", "tenant", 0),
        ("query", "tenant", 101),
    ],
)
@pytest.mark.asyncio
async def test_retrieval_rejects_invalid_public_inputs(query, tenant_id, top_k) -> None:
    """A blank query or tenant, or a ``top_k`` outside 1 to 100, is refused."""
    service = RuntimeRetrievalService(
        resources=_resources(),
        policy=_policy(),
    )

    with pytest.raises(ValueError):
        await service.retrieve(
            query, tenant_id=tenant_id, top_k=top_k, access=reader_access("tenant")
        )
