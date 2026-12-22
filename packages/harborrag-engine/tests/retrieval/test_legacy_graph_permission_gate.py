"""Graph dispatch remains fail-closed when no structural repository is configured."""

from dataclasses import replace

import pytest

from harborrag_core.chunking import RelationType
from harborrag_core.contracts.errors import HarborCapabilityError
from harborrag_core.retrieval import GraphTripletQuery
from harborrag_core.security import AccessContext
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import (
    GRAPH_SEARCH_CLOSED_REASON,
    CanonicalTopology,
    policy,
    resources,
)

pytestmark = [pytest.mark.unit, pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)]


@pytest.mark.asyncio
async def test_document_authority_does_not_invent_a_graph_backend() -> None:
    """A document topology alone does not make graph search available."""
    service = RuntimeRetrievalService(
        resources=replace(resources(), topology_repository=CanonicalTopology()),
        policy=policy(),
    )
    with pytest.raises(HarborCapabilityError, match="graph retrieval is not configured"):
        await service.search_graph_triplets(
            GraphTripletQuery(predicate=RelationType.LINKS_TO),
            access=AccessContext.system("tenant-1"),
        )
    assert service._graph_search is None


@pytest.mark.asyncio
async def test_missing_graph_backend_precedes_path_and_subgraph_dispatch() -> None:
    """Without a graph backend, path and subgraph searches fail before reading the query."""
    service = RuntimeRetrievalService(
        resources=replace(resources(), topology_repository=CanonicalTopology()),
        policy=policy(),
    )
    for method in (service.search_graph_paths, service.search_graph_subgraph):
        with pytest.raises(HarborCapabilityError, match="graph retrieval is not configured"):
            await method(None, access=AccessContext.system("tenant-1"))
