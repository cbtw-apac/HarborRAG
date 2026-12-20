"""Graph-facing operations mixed into the authoritative retrieval service.

Graph reads do not carry the caller's scope yet, so every graph search is refused
before any store call until the graph filter lands.
"""

from __future__ import annotations

from harborrag_core.retrieval import (
    GraphPathQuery,
    GraphSubgraphQuery,
    GraphTripletQuery,
)
from harborrag_core.security import AccessContext
from harborrag_engine.retrieval import (
    AuthoritativeGraphSearch,
    AuthoritativePathResult,
    AuthoritativeSubgraphResult,
    AuthoritativeTripletResult,
)
from harborrag_engine.retrieval.access_guards import refuse_graph_search


class RuntimeGraphRetrievalMixin:
    """Expose the graph searches of the retrieval service, all refused for now."""

    _graph_search: AuthoritativeGraphSearch | None

    @property
    def graph_retrieval_available(self) -> bool:
        """Whether this deployment configured a knowledge graph to read.

        True means a graph is configured, not that it can be searched. Every graph
        search is refused with ``GraphSearchClosedError`` whatever this returns.
        """
        return self._graph_search is not None

    async def search_graph_triplets(
        self,
        query: GraphTripletQuery,
        *,
        access: AccessContext,
    ) -> AuthoritativeTripletResult:
        """Refuse a graph triplet search before any store call.

        Args:
            query: The triplets asked for; never read.
            access: The caller; never read.

        Returns:
            Never returns.

        Raises:
            GraphSearchClosedError: Always, while graph search is closed.
        """
        refuse_graph_search()

    async def search_graph_paths(
        self,
        query: GraphPathQuery,
        *,
        access: AccessContext,
    ) -> AuthoritativePathResult:
        """Refuse a graph path search before any store call.

        Args:
            query: The paths asked for; never read.
            access: The caller; never read.

        Returns:
            Never returns.

        Raises:
            GraphSearchClosedError: Always, while graph search is closed.
        """
        refuse_graph_search()

    async def search_graph_subgraph(
        self,
        query: GraphSubgraphQuery,
        *,
        access: AccessContext,
    ) -> AuthoritativeSubgraphResult:
        """Refuse a subgraph search before any store call.

        Args:
            query: The subgraph asked for; never read.
            access: The caller; never read.

        Returns:
            Never returns.

        Raises:
            GraphSearchClosedError: Always, while graph search is closed.
        """
        refuse_graph_search()
