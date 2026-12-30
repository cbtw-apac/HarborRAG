"""The runtime graph facade refuses before it opens retrieval or reaches the graph."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

import pytest

from harborrag_core.contracts.errors import GraphSearchClosedError
from harborrag_core.contracts.reader import (
    GraphPathRequest,
    GraphSubgraphRequest,
    GraphTripletRequest,
)
from harborrag_core.retrieval import GraphPathQuery, GraphSubgraphQuery, GraphTripletQuery
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import (
    RecordingStore,
    policy,
    reader_access,
    resources,
)
from harborrag_runtime.retrieval.facades import GraphFacade

pytestmark = [pytest.mark.unit, pytest.mark.acl]

NODE = "node-alpha"


class _Owner:
    """The owner the graph facade opens its retrieval service through.

    Args:
        service: The retrieval service the facade would use.

    Attributes:
        opened: How many times the facade asked for the service.
    """

    opened: int

    def __init__(self, service: RuntimeRetrievalService) -> None:
        self._service = service
        self.opened = 0

    async def _retrieval_service(self) -> RuntimeRetrievalService:
        """Count the request and return the service."""
        self.opened += 1
        return self._service


def _triplets(facade: GraphFacade) -> Awaitable[object]:
    return facade.search_triplets(
        GraphTripletRequest(access=reader_access(), query=GraphTripletQuery(subject=NODE))
    )


def _paths(facade: GraphFacade) -> Awaitable[object]:
    return facade.find_paths(
        GraphPathRequest(
            access=reader_access(),
            query=GraphPathQuery(start_node=NODE, end_node="node-beta"),
        )
    )


def _subgraph(facade: GraphFacade) -> Awaitable[object]:
    return facade.expand_subgraph(
        GraphSubgraphRequest(access=reader_access(), query=GraphSubgraphQuery(start_node=NODE))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "search",
    [
        pytest.param(_triplets, id="search_triplets"),
        pytest.param(_paths, id="find_paths"),
        pytest.param(_subgraph, id="expand_subgraph"),
    ],
)
async def test_graph_facade_refused_before_the_store(
    search: Callable[[GraphFacade], Awaitable[object]],
) -> None:
    """A whole-tenant reader's graph search through the facade opens and reads nothing.

    Mutant killed: the facade delegating to the retrieval service as before, which opens
    every retrieval backend on first use.
    """
    graph, topology = RecordingStore(), RecordingStore()
    owner = _Owner(
        RuntimeRetrievalService(
            resources=replace(resources(graph=graph), topology_repository=topology),
            policy=policy(),
        )
    )

    with pytest.raises(GraphSearchClosedError, match="graph search is closed"):
        await search(GraphFacade(owner))

    assert owner.opened == 0
    assert graph.calls == []
    assert topology.calls == []
