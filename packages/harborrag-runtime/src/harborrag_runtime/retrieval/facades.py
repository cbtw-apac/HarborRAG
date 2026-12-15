"""Reader façades shared by the SDK and reader-only application.

Each façade turns a transport-independent reader request into one
``RuntimeRetrievalService`` call and its response; no retrieval logic lives here.

Start from: RetrievalFacade, KnowledgeFacade, GraphFacade.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from typing import TYPE_CHECKING, Protocol

from harborrag_core.contracts.reader import (
    DocumentContextRequest,
    DocumentContextResponse,
    DocumentListRequest,
    DocumentListResponse,
    EntityFindRequest,
    EntityFindResponse,
    EvidenceReadRequest,
    EvidenceReadResponse,
    GraphNodeResolveRequest,
    GraphNodeResolveResponse,
    GraphPathRequest,
    GraphPathResponse,
    GraphSubgraphRequest,
    GraphSubgraphResponse,
    GraphTripletRequest,
    GraphTripletResponse,
    RetrievalRequest,
    RetrievalResponse,
    SourceListRequest,
    SourceListResponse,
)
from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition

if TYPE_CHECKING:
    from harborrag_core.security.context import AccessContext
    from harborrag_core.security.grants import CallerAccess
    from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
    from harborrag_engine.security.access_service import AccessRequest


class _ReaderOwner(Protocol):
    async def _retrieval_service(self) -> RuntimeRetrievalService: ...


class RetrievalFacade:
    """Passage and entity search.

    Args:
        owner: Runtime that opens the retrieval service on first use.
    """

    def __init__(self, owner: _ReaderOwner) -> None:
        self._owner = owner

    async def search(self, request: RetrievalRequest) -> RetrievalResponse:
        """Search passages for ``request`` and return them with plain-dict diagnostics.

        A malformed range filter raises ``ValueError``.

        Args:
            request: Search to run.

        Returns:
            The passages, diagnostics and topology evidence.
        """
        from harborrag_engine.retrieval.service.contracts import RetrievalOptions

        service = await self._owner._retrieval_service()
        report = await service.retrieve(
            request.query,
            tenant_id=str(request.access.tenant_id),
            top_k=request.top_k,
            access=request.access,
            options=RetrievalOptions(
                lane=request.lane,
                filters=_build_vector_filter(request.filters),
                observe_graph=request.observe_graph,
                graph_seeds=request.graph_seed_node_keys,
                mode=request.mode,
                rerank=request.rerank,
            ),
        )
        return RetrievalResponse(
            request_id=report.request_id,
            lane=report.lane,
            results=report.results,
            diagnostics=asdict(report.diagnostics),
            evidence=report.evidence,
        )

    async def find_entities(self, request: EntityFindRequest) -> EntityFindResponse:
        """Rank source entities for ``request``."""
        service = await self._owner._retrieval_service()
        return await service.find_entities(request)

    async def check_request(self, caller: CallerAccess, request: AccessRequest) -> AccessContext:
        """Decide what data ``caller`` may search, with the retrieval service's access service.

        That service also runs the final check on every search, so the scope and the
        check read the same permission store. Lookups of named projects and sources are
        never cached.

        Args:
            caller: The caller, fresh from the key check of this request.
            request: The action, tenant and named projects and sources.

        Returns:
            The caller, the tenant and the scope every later search must filter on.

        Raises:
            TenantRequiredError: The caller reaches every tenant and the request names none.
            HarborNotFoundError: The tenant or a named item lies outside the grants.
            HarborAuthError: The role is too low for the action (``forbidden`` is set).
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        service = await self._owner._retrieval_service()
        return await service.access_service.check_request(caller, request)


class GraphFacade:
    """Knowledge-graph triplet, path and subgraph search.

    Args:
        owner: Runtime that opens the retrieval service on first use.
    """

    def __init__(self, owner: _ReaderOwner) -> None:
        self._owner = owner

    async def search_triplets(
        self,
        request: GraphTripletRequest,
    ) -> GraphTripletResponse:
        """Return the triplets that match ``request``."""
        service = await self._owner._retrieval_service()
        result = await service.search_graph_triplets(request.query, access=request.access)
        return GraphTripletResponse(
            triplets=result.triplets,
            diagnostics=asdict(result.diagnostics),
        )

    async def find_paths(self, request: GraphPathRequest) -> GraphPathResponse:
        """Return the graph paths that match ``request``."""
        service = await self._owner._retrieval_service()
        result = await service.search_graph_paths(request.query, access=request.access)
        return GraphPathResponse(
            paths=result.paths,
            diagnostics=asdict(result.diagnostics),
        )

    async def expand_subgraph(
        self,
        request: GraphSubgraphRequest,
    ) -> GraphSubgraphResponse:
        """Return the subgraph around ``request``'s seed nodes."""
        service = await self._owner._retrieval_service()
        result = await service.search_graph_subgraph(request.query, access=request.access)
        return GraphSubgraphResponse(
            nodes=result.graph.nodes,
            relations=result.graph.relations,
            diagnostics=asdict(result.diagnostics),
        )


class KnowledgeFacade:
    """Canonical evidence and semantic reads used by MCP and the SDK.

    Args:
        owner: Runtime that opens the retrieval service on first use.
    """

    def __init__(self, owner: _ReaderOwner) -> None:
        self._owner = owner

    async def list_documents(self, request: DocumentListRequest) -> DocumentListResponse:
        """Return one page of the documents the caller can read."""
        service = await self._owner._retrieval_service()
        return await service.list_documents(request)

    async def read_evidence(self, request: EvidenceReadRequest) -> EvidenceReadResponse:
        """Return the requested chunks with their provenance and availability."""
        service = await self._owner._retrieval_service()
        return await service.read_evidence(request)

    async def get_document_context(
        self, request: DocumentContextRequest
    ) -> DocumentContextResponse:
        """Return a window of consecutive chunks of one document."""
        service = await self._owner._retrieval_service()
        return await service.get_document_context(request)

    async def list_sources(self, request: SourceListRequest) -> SourceListResponse:
        """Return one page of the source scopes the caller can read."""
        service = await self._owner._retrieval_service()
        return await service.list_readable_sources(request)

    async def resolve_graph_nodes(
        self, request: GraphNodeResolveRequest
    ) -> GraphNodeResolveResponse:
        """Return the graph nodes that ``request``'s selector matches."""
        service = await self._owner._retrieval_service()
        return await service.resolve_graph_nodes(request)


_RANGE_OPERATORS = {
    "gte": FilterOperator.GREATER_THAN_OR_EQUAL,
    "gt": FilterOperator.GREATER_THAN,
    "lte": FilterOperator.LESS_THAN_OR_EQUAL,
    "lt": FilterOperator.LESS_THAN,
}


def _build_vector_filter(filters: dict[str, object]) -> VectorFilter | None:
    """Map ``{"field": value}`` onto payload conditions.

    A scalar is an equality, a list is set membership, and a mapping of bounds
    (``{"fields.years_of_experience": {"gte": 3}}``) is a range on a number.
    """
    if not filters:
        return None
    return VectorFilter(
        must=[
            condition
            for name, value in sorted(filters.items())
            for condition in _conditions(name, value)
        ]
    )


def _conditions(name: str, value: object) -> list[VectorFilterCondition]:
    if isinstance(value, Mapping):
        conditions = []
        for bound, raw in value.items():
            operator = _RANGE_OPERATORS.get(str(bound))
            if operator is None or isinstance(raw, bool) or not isinstance(raw, int | float):
                raise ValueError(
                    f"filter {name!r} range bound {bound!r} must be one of "
                    f"{', '.join(_RANGE_OPERATORS)} with a number"
                )
            conditions.append(VectorFilterCondition(field=name, operator=operator, value=raw))
        if not conditions:
            raise ValueError(f"filter {name!r} range has no bounds")
        return conditions
    operator = FilterOperator.IN if isinstance(value, list | tuple) else FilterOperator.EQUALS
    return [VectorFilterCondition(field=name, operator=operator, value=value)]
