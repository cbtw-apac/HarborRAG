"""Authoritative graph retrieval over rebuildable projections.

Every record the graph store returns is checked against the active document versions in
the control database and the caller's permissions before it is shown.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from harborrag_core.ingestion import (
    ActiveDocumentVersion,
    GraphEdgeRecord,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeGraphTraversal,
)
from harborrag_core.ports import GraphRetrievalRepositoryPort
from harborrag_core.retrieval import (
    GraphDirection,
    GraphPath,
    GraphPathQuery,
    GraphSubgraphQuery,
    GraphTriplet,
    GraphTripletQuery,
)
from harborrag_core.storage import StorageOperationContext

from .active_versions import ActiveVersionResolver
from .graph_metadata import selector_matches, supported_nodes
from .graph_visibility import (
    GraphVisibilityAuthorizer,
    apply_graph_permissions,
    graph_access_scope,
    reachable_subgraph,
    require_node_key_selectors,
    store_truncated,
)

_CANDIDATE_MULTIPLIER = 4
"""How much wider than asked a request to the graph store is.

Stale and unpublished records are dropped after the store has answered, so asking for
exactly what the caller wants yields fewer whenever the neighborhood holds superseded
versions. Widening first keeps the shortfall a property of the graph, not of the filter.
"""
_MAX_CANDIDATES = 100
"""The ``le=100`` bound of every query model, which a widened request never exceeds."""


def _candidate_limit(requested: int) -> int:
    """Return the widened limit of a request for ``requested`` results."""
    return min(_MAX_CANDIDATES, max(requested, requested * _CANDIDATE_MULTIPLIER))


@dataclass(frozen=True, slots=True)
class GraphSearchDiagnostics:
    """What a graph search dropped and why, without counting denied records.

    Attributes:
        candidate_count: Store results the caller may read.
        accepted_count: Results returned.
        stale_count: Results of a superseded document version.
        unpublished_count: Results of a document with no active version.
        projection_truncated: The graph holds more than was returned.
    """

    candidate_count: int
    accepted_count: int
    stale_count: int
    unpublished_count: int
    projection_truncated: bool


@dataclass(frozen=True, slots=True)
class AuthoritativeTripletResult:
    """The triplets a search returned, with its diagnostics.

    Attributes:
        triplets: Active triplets the caller may read.
        diagnostics: What the search dropped.
    """

    triplets: tuple[GraphTriplet, ...]
    diagnostics: GraphSearchDiagnostics


@dataclass(frozen=True, slots=True)
class AuthoritativePathResult:
    """The paths a search returned, with its diagnostics.

    Attributes:
        paths: Active paths the caller may read.
        diagnostics: What the search dropped.
    """

    paths: tuple[GraphPath, ...]
    diagnostics: GraphSearchDiagnostics
    unresolved_endpoints: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthoritativeSubgraphResult:
    """The neighborhood a search returned, with its diagnostics.

    Attributes:
        graph: The active nodes and relations the caller may read.
        diagnostics: What the search dropped.
    """

    graph: KnowledgeGraphTraversal
    diagnostics: GraphSearchDiagnostics


class AuthoritativeGraphSearch:
    """Reject graph records whose document versions are not active in Postgres.

    Args:
        repository: The graph store.
        active_versions: Reads the active version of each document.
        authorizer: The caller's permission reads, or ``None`` to skip them.
    """

    def __init__(
        self,
        repository: GraphRetrievalRepositoryPort,
        active_versions: ActiveVersionResolver,
        authorizer: GraphVisibilityAuthorizer | None = None,
    ) -> None:
        self._repository = repository
        self._active_versions = active_versions
        self._authorizer = authorizer

    async def triplets(
        self,
        query: GraphTripletQuery,
        *,
        context: StorageOperationContext,
    ) -> AuthoritativeTripletResult:
        """Return active triplets the caller may read that match the query.

        Args:
            query: The triplet to match.
            context: Storage context of the caller and tenant.

        Returns:
            The matching triplets and the search's diagnostics.

        Raises:
            HarborAuthorizationUnavailableError: Past the document enumeration budget,
                a selector is not a node key.
        """
        access_scope = await graph_access_scope(self._authorizer, context)
        require_node_key_selectors(access_scope, (query.subject, query.object))
        candidate_limit = _candidate_limit(query.limit)
        candidates = await self._repository.search_triplets(
            query.model_copy(update={"limit": candidate_limit, "access_scope": access_scope}),
            context=context,
        )
        visibility = await self._visibility(
            tuple(
                node
                for triplet in candidates.triplets
                for node in (triplet.subject, triplet.object)
            ),
            tuple(triplet.predicate for triplet in candidates.triplets),
            context=context,
        )
        accepted: list[GraphTriplet] = []
        stale = unpublished = 0
        visible_candidates = 0
        for triplet in candidates.triplets:
            state = self._item_state(
                (triplet.subject, triplet.object),
                (triplet.predicate,),
                visibility,
            )
            if state == "denied":
                continue
            visible_candidates += 1
            if state == "active":
                subject, object_node = supported_nodes(
                    (triplet.subject, triplet.object), (triplet.predicate,)
                )
                if selector_matches(subject, query.subject) and selector_matches(
                    object_node, query.object
                ):
                    accepted.append(
                        triplet.model_copy(update={"subject": subject, "object": object_node})
                    )
            elif state == "unpublished":
                unpublished += 1
            else:
                stale += 1
        selected = tuple(accepted[: query.limit])
        return AuthoritativeTripletResult(
            triplets=selected,
            diagnostics=GraphSearchDiagnostics(
                candidate_count=visible_candidates,
                accepted_count=len(selected),
                stale_count=stale,
                unpublished_count=unpublished,
                projection_truncated=(
                    store_truncated(access_scope, truncated=candidates.truncated)
                    or len(accepted) > query.limit
                ),
            ),
        )

    async def paths(
        self,
        query: GraphPathQuery,
        *,
        context: StorageOperationContext,
    ) -> AuthoritativePathResult:
        """Return active paths the caller may read between the two selectors.

        Args:
            query: The two selectors and the path bounds.
            context: Storage context of the caller and tenant.

        Returns:
            The paths and the search's diagnostics.

        Raises:
            HarborAuthorizationUnavailableError: Past the document enumeration budget,
                a selector is not a node key.
        """
        access_scope = await graph_access_scope(self._authorizer, context)
        require_node_key_selectors(access_scope, (query.start_node, query.end_node))
        # TODO: fetch longer readable paths when the shortest ones cross a denied document
        candidate_limit = _candidate_limit(query.max_paths)
        candidates = await self._repository.find_paths(
            query.model_copy(update={"max_paths": candidate_limit, "access_scope": access_scope}),
            context=context,
        )
        visibility = await self._visibility(
            tuple(node for path in candidates.paths for node in path.nodes),
            tuple(relation for path in candidates.paths for relation in path.relations),
            context=context,
        )
        accepted: list[GraphPath] = []
        stale = unpublished = 0
        visible_candidates = 0
        for path in candidates.paths:
            state = self._item_state(path.nodes, path.relations, visibility)
            if state == "denied":
                continue
            visible_candidates += 1
            if state == "active":
                nodes = supported_nodes(path.nodes, path.relations)
                if selector_matches(nodes[0], query.start_node) and selector_matches(
                    nodes[-1], query.end_node
                ):
                    accepted.append(path.model_copy(update={"nodes": nodes}))
            elif state == "unpublished":
                unpublished += 1
            else:
                stale += 1
        selected = tuple(accepted[: query.max_paths])
        return AuthoritativePathResult(
            paths=selected,
            unresolved_endpoints=candidates.unresolved_endpoints,
            diagnostics=GraphSearchDiagnostics(
                candidate_count=visible_candidates,
                accepted_count=len(selected),
                stale_count=stale,
                unpublished_count=unpublished,
                projection_truncated=(
                    store_truncated(access_scope, truncated=candidates.truncated)
                    or len(accepted) > query.max_paths
                ),
            ),
        )

    async def subgraph(
        self,
        query: GraphSubgraphQuery,
        *,
        context: StorageOperationContext,
    ) -> AuthoritativeSubgraphResult:
        """Return the active neighborhood the caller may read around the selector.

        Args:
            query: The selector and the neighborhood bounds.
            context: Storage context of the caller and tenant.

        Returns:
            The neighborhood and the search's diagnostics.

        Raises:
            HarborAuthorizationUnavailableError: Past the document enumeration budget,
                a selector is not a node key.
        """
        access_scope = await graph_access_scope(self._authorizer, context)
        require_node_key_selectors(access_scope, (query.start_node,))
        candidates = await self._repository.expand_subgraph(
            query.model_copy(
                update={
                    "max_nodes": _candidate_limit(query.max_nodes),
                    "access_scope": access_scope,
                }
            ),
            context=context,
        )
        return await self._accept_subgraph(
            candidates.model_copy(
                update={"truncated": store_truncated(access_scope, truncated=candidates.truncated)}
            ),
            max_nodes=query.max_nodes,
            selector=query.start_node,
            direction=query.direction,
            context=context,
        )

    async def _accept_subgraph(
        self,
        candidates: KnowledgeGraphTraversal,
        *,
        max_nodes: int,
        selector: str,
        direction: GraphDirection,
        context: StorageOperationContext,
    ) -> AuthoritativeSubgraphResult:
        """Keep the reachable active neighborhood the caller may read.

        Truncation means the graph holds more than was returned, which tells a caller
        whether to widen. Rejected nodes alone do not set it: the request was widened
        before filtering, so a short result that was not cut means the neighborhood really
        is that small, and ``stale_count`` reports the rejections.
        """
        visibility = await self._visibility(candidates.nodes, candidates.relations, context=context)
        active_nodes = tuple(
            node for node in candidates.nodes if visibility.get(node.node_key) == "active"
        )
        active_relations = tuple(
            relation
            for relation in candidates.relations
            if visibility.get(relation.relation_id) == "active"
        )
        described_nodes = supported_nodes(active_nodes, active_relations)
        accepted_nodes, accepted_relations, reachable_count = reachable_subgraph(
            described_nodes,
            active_relations,
            selector=selector,
            direction=direction,
            max_nodes=max_nodes,
        )
        stale = sum(visibility[node.node_key] == "stale" for node in candidates.nodes)
        unpublished = sum(visibility[node.node_key] == "unpublished" for node in candidates.nodes)
        truncated = candidates.truncated or reachable_count > max_nodes
        return AuthoritativeSubgraphResult(
            graph=KnowledgeGraphTraversal(
                nodes=accepted_nodes,
                relations=accepted_relations,
                truncated=truncated,
            ),
            diagnostics=GraphSearchDiagnostics(
                candidate_count=sum(
                    visibility[node.node_key] != "denied" for node in candidates.nodes
                ),
                accepted_count=len(accepted_nodes),
                stale_count=stale,
                unpublished_count=unpublished,
                projection_truncated=truncated,
            ),
        )

    async def _visibility(
        self,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> dict[str, str]:
        """Return each record's state: active, stale, unpublished or denied."""
        unique: dict[str, GraphNodeRecord | GraphEdgeRecord] = {
            node.node_key: node for node in nodes
        }
        unique.update({relation.relation_id: relation for relation in relations})
        document_ids = tuple(
            dict.fromkeys(
                str(node.document_id)
                for node in unique.values()
                if node.ownership_scope == GraphOwnershipScope.DOCUMENT_VERSION
                and node.document_id is not None
            )
        )
        active = await self._active_versions.active_versions(document_ids)
        states = {key: self._node_state(record, active) for key, record in unique.items()}
        return await apply_graph_permissions(unique, states, self._authorizer, context)

    @staticmethod
    def _node_state(
        node: GraphNodeRecord | GraphEdgeRecord,
        active: Mapping[str, ActiveDocumentVersion],
    ) -> str:
        """Return a record's state against the active document versions.

        An old source-owned assertion has no support that can be checked on its own, so it
        is stale until its scope is rebuilt with supports.
        """
        if node.ownership_scope != GraphOwnershipScope.DOCUMENT_VERSION:
            if (
                isinstance(node, GraphEdgeRecord)
                and node.relation_type.value != "has_data_source"
                and node.attributes.get("logical_view") is not True
            ):
                return "stale"
            return "active"
        version = active.get(str(node.document_id))
        if version is None:
            return "unpublished"
        if str(version.document_version_id) != str(node.document_version_id):
            return "stale"
        return "active"

    @classmethod
    def _item_state(
        cls,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        visibility: Mapping[str, str],
    ) -> str:
        """Return the worst state among an item's nodes and relations."""
        states = {visibility.get(node.node_key, "unpublished") for node in nodes}
        states.update(visibility.get(relation.relation_id, "unpublished") for relation in relations)
        if "denied" in states:
            return "denied"
        if "unpublished" in states:
            return "unpublished"
        if "stale" in states:
            return "stale"
        return "active"
