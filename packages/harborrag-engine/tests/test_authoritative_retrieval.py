"""The authoritative search widens past stale hits and reads each lane within the scope."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace

import pytest

from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.schemas.vector import SparseVector, VectorSearchResult
from harborrag_core.security import AccessScope
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.retrieval import (
    AuthoritativeProjectionSearch,
    AuthoritativeSearchRequest,
    RetrievalLane,
)
from harborrag_engine.security import AccessService, AccessServiceOptions, DropReason
from harborrag_engine.testing.retrieval_fakes import fake_document, reader_access

pytestmark = pytest.mark.unit

READER = reader_access()
SCOPE = READER.scope
CONTEXT = StorageOperationContext.for_access(READER)


def access_with(versions: Mapping[str, str], *, hidden: Collection[str] = ()) -> AccessService:
    """Return an access service whose store holds each document at its ACTIVE version.

    The documents in ``hidden`` belong to a source outside ``SCOPE``.
    """
    store = InMemoryAccessStore()
    for document_id, version in versions.items():
        facts = fake_document(document_id, version)
        if document_id in hidden:
            facts = replace(facts, labels=replace(facts.labels, tenant_id="tenant-hidden"))
        store.put_document(facts)
    return AccessService(store, AccessServiceOptions(environment="dev"))


class SearchRepository:
    """A vector store that answers every lane with the first ``top_k`` of a fixed ranking.

    Each query is recorded with its context, and each access in ``accesses``.
    """

    def __init__(
        self,
        evidence: Sequence[VectorSearchResult],
    ) -> None:
        self._evidence = list(evidence)
        self.dense_queries = []
        self.sparse_queries = []
        self.hybrid_queries = []
        self.accesses: list[AccessScope] = []

    async def search(self, query, *, access, context):
        """Record the dense query and return the top of the ranking."""
        self.dense_queries.append((query, context))
        self.accesses.append(access)
        return self._select(query.index_name, query.top_k)

    async def sparse_search(self, query, *, access, context):
        """Record the sparse query and return the top of the ranking."""
        self.sparse_queries.append((query, context))
        self.accesses.append(access)
        return self._select(query.index_name, query.top_k)

    async def hybrid_search(self, query, *, access, context):
        """Record the hybrid query and return the top of the ranking."""
        self.hybrid_queries.append((query, context))
        self.accesses.append(access)
        return self._select(query.index_name, query.top_k)

    def _select(self, collection: str, limit: int) -> list[VectorSearchResult]:
        del collection
        return self._evidence[:limit]


def _candidate(index: int, *, version: str) -> VectorSearchResult:
    return VectorSearchResult(
        id=f"point-{index}",
        score=0.9,
        raw_score=0.9,
        payload={
            "chunk_id": f"chunk-{index}",
            "document_id": f"document-{index}",
            "document_version_id": version,
        },
    )


@pytest.mark.asyncio
async def test_search_expands_past_stale_top_k_candidates() -> None:
    """A window of stale hits widens until an active one is found, each pass in scope."""
    evidence = [
        *(_candidate(index, version="stale") for index in range(25)),
        _candidate(25, version="active-25"),
    ]
    repository = SearchRepository(evidence)
    search = AuthoritativeProjectionSearch(
        repository,
        access_with({f"document-{index}": f"active-{index}" for index in range(26)}),
        over_fetch_factor=3,
    )

    result = await search.search(
        AuthoritativeSearchRequest(
            lane=RetrievalLane.DENSE,
            top_k=1,
            dense_vector=(1.0, 0.0, 0.0),
        ),
        access=SCOPE,
        context=CONTEXT,
    )

    assert [candidate.id for candidate in result.candidates] == ["point-25"]
    assert result.diagnostics.search_window == 20
    assert result.diagnostics.stale_count == 25
    assert result.drops == {DropReason.NOT_ACTIVE: 25}
    assert [query.top_k for query, _ in repository.dense_queries] == [
        20,
        40,
    ]
    assert repository.accesses == [SCOPE, SCOPE]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_hits_outside_the_callers_access_do_not_show_in_the_diagnostics() -> None:
    """Hidden hits widen the search, and the diagnostics read as if there were none.

    Mutants killed: the last pass's window reported, so a caller with one readable hit sees
    a window of 40 and learns that hidden documents matched its query; and a window that
    differs only when something was hidden, which tells the caller the same.
    """
    evidence = [
        *(_candidate(index, version=f"active-{index}") for index in range(25)),
        _candidate(25, version="active-25"),
    ]
    repository = SearchRepository(evidence)
    search = AuthoritativeProjectionSearch(
        repository,
        access_with(
            {f"document-{index}": f"active-{index}" for index in range(26)},
            hidden={f"document-{index}" for index in range(25)},
        ),
        over_fetch_factor=3,
    )

    result = await search.search(
        AuthoritativeSearchRequest(lane=RetrievalLane.DENSE, top_k=1, dense_vector=(1.0, 0.0, 0.0)),
        access=SCOPE,
        context=CONTEXT,
    )

    assert [candidate.id for candidate in result.candidates] == ["point-25"]
    assert result.drops == {DropReason.OUT_OF_SCOPE: 25}
    assert [query.top_k for query, _ in repository.dense_queries] == [20, 40]
    assert result.diagnostics.search_window == 20
    assert result.diagnostics.candidate_count == 1


@pytest.mark.asyncio
async def test_sparse_lane_uses_sparse_profile_without_payload_only_filters() -> None:
    """The sparse lane sends one sparse query with no filter, and no other lane runs."""
    candidate = _candidate(1, version="active-1")
    repository = SearchRepository([candidate])
    search = AuthoritativeProjectionSearch(
        repository, access_with({"document-1": "active-1"}), over_fetch_factor=3
    )

    result = await search.search(
        AuthoritativeSearchRequest(
            lane=RetrievalLane.SPARSE,
            top_k=1,
            sparse_vector=SparseVector(indices=[7], values=[1.0]),
        ),
        access=SCOPE,
        context=CONTEXT,
    )

    assert [item.id for item in result.candidates] == ["point-1"]
    assert not repository.dense_queries
    assert not repository.hybrid_queries
    assert len(repository.sparse_queries) == 1
    assert all(query.filters is None for query, _ in repository.sparse_queries)
