"""Optional graph observation attached to an authoritative retrieval response.

Seeds cover the whole result set rather than an arbitrary prefix: provenance that
describes three of ten results is worse than none, because a caller cannot tell
which results it covers. The cap bounds the fan-out for large ``top_k``.

Depth 2 is what provenance needs: a chunk reaches its Structure in one hop and the
owning DocumentVersion in a second. Depth 4 paid for two more hops the summary never
read, but this is not a net saving: raising the seed count from 3 to 10 outweighs the
shallower walk (about 0.6 ms to 2.2 ms of FalkorDB time on a 3.2k-node graph). The
traversals run concurrently and observation is opt-in. Walks are undirected because
HAS_CHUNK and CONTAINS both point down the spine towards the chunk, so an outgoing
walk from a chunk seed cannot reach its own document, and memory seeds are arbitrary
graph nodes whose relations point either way.

Caller-supplied seeds, the graph entities this session's recalled memories
reference, get their own allowance on top of the result-seed budget. Sharing it
would let memory crowd out result provenance. Five is the same order as the recall
``top_k`` that produces them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.indexing import VectorSearchResult
from harborrag_core.ingestion import GraphNodeRecord, KnowledgeGraphTraversal, KnowledgeNodeKind
from harborrag_core.ports.indexing import GRAPH_ACCESS_REQUIRED_MESSAGE
from harborrag_core.retrieval import compact_node, compact_relation
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.retrieval.graph_visibility import (
    GraphVisibilityAuthorizer,
    graph_access_scope,
)

from .contracts import GraphDocumentSummary, GraphResultNeighborhood, KnowledgeGraphReader
from .validation import required_text

logger = logging.getLogger("harborrag.engine.retrieval.service.graph_observation")

_GRAPH_SEED_LIMIT = 10
_GRAPH_OBSERVE_DEPTH = 2
_GRAPH_OBSERVE_MAX_NODES = 100
_GRAPH_OBSERVE_DIRECTION = "both"
_MEMORY_SEED_LIMIT = 5


@dataclass(frozen=True, slots=True)
class GraphObservation:
    """Structure surrounding the retrieved candidates.

    The counts answer "is the graph populated here"; ``documents`` answers "what are
    these results, structurally" -- the grouping a vector payload cannot express, since
    each payload knows only its own document and section.
    """

    nodes: int = 0
    relations: int = 0
    truncated: bool = False
    documents: tuple[GraphDocumentSummary, ...] = field(default_factory=tuple)


class GraphObserver:
    """Summarise the graph around retrieved candidates, inside the caller's access scope.

    A graph outage never fails retrieval. A caller without a graph access scope is
    refused.

    Args:
        graph: Graph the observation walks.
        authorizer: Resolves the documents and source scopes the caller may read.
            Without one there is no scope, so every walk is refused.
    """

    def __init__(
        self,
        graph: KnowledgeGraphReader,
        authorizer: GraphVisibilityAuthorizer | None = None,
    ) -> None:
        self._graph = graph
        self._authorizer = authorizer

    async def observe(
        self,
        candidates: Sequence[VectorSearchResult],
        *,
        context: StorageOperationContext,
        request_id: str,
        memory_seeds: Sequence[str] = (),
    ) -> GraphObservation:
        """Return the surrounding structure, or an empty summary if observation fails.

        Graph observation is a diagnostic extra. A graph outage must degrade the
        response rather than fail a retrieval the vector store already answered. An
        access refusal is not an outage, so it is raised.

        ``memory_seeds`` widens the walk with nodes the caller already knows are
        relevant -- the entities this session's recalled memories reference --
        so the structure around them is summarised even when no vector result
        landed on them.

        Args:
            candidates: Vector results whose chunks seed the walk.
            context: Storage context of the caller's retrieval.
            request_id: Retrieval request the warning of a failed walk names.
            memory_seeds: Graph nodes this session's recalled memories reference.

        Returns:
            The structure around the seeds, or an empty summary after a graph outage.

        Raises:
            HarborAccessFilterRequiredError: The caller has no graph access scope, or
                one the graph store refuses.
        """
        try:
            return await self._observe(candidates, context=context, memory_seeds=memory_seeds)
        except HarborAccessFilterRequiredError:
            raise
        except Exception:  # noqa: BLE001 - a graph outage degrades to an empty summary, logged
            logger.warning(
                "Optional graph observation failed",
                extra={"request_id": request_id},
                exc_info=True,
            )
            return GraphObservation()

    async def _observe(
        self,
        candidates: Sequence[VectorSearchResult],
        *,
        context: StorageOperationContext,
        memory_seeds: Sequence[str],
    ) -> GraphObservation:
        """Walk the graph from result and memory seeds and summarise what it reached.

        Every walk contributes documents, so a document only memory reached is
        still summarised. ``related_results`` is built from the result walks
        alone, because its ``result_id`` is contractually a vector result's chunk
        id and a memory seed is not one.
        """
        results = tuple(
            dict.fromkeys(required_text(candidate.payload, "chunk_id") for candidate in candidates)
        )[:_GRAPH_SEED_LIMIT]
        extra = tuple(
            key
            for key in dict.fromkeys(seed.strip() for seed in memory_seeds if seed.strip())
            if key not in results
        )[:_MEMORY_SEED_LIMIT]
        if not results and not extra:
            return GraphObservation()
        access_scope = await graph_access_scope(self._authorizer, context)
        if access_scope is None:
            raise HarborAccessFilterRequiredError(GRAPH_ACCESS_REQUIRED_MESSAGE)
        walks = await asyncio.gather(
            *(
                self._graph.traverse(
                    node_key,
                    max_depth=_GRAPH_OBSERVE_DEPTH,
                    max_nodes=_GRAPH_OBSERVE_MAX_NODES,
                    direction=_GRAPH_OBSERVE_DIRECTION,
                    access_scope=access_scope,
                    context=context,
                )
                for node_key in (*results, *extra)
            )
        )
        nodes = {node.node_key: node for traversal in walks for node in traversal.nodes}
        relation_ids = {
            relation.relation_id for traversal in walks for relation in traversal.relations
        }
        return GraphObservation(
            nodes=len(nodes),
            relations=len(relation_ids),
            truncated=any(traversal.truncated for traversal in walks),
            documents=_summarise_documents(
                tuple(nodes.values()),
                tuple(zip(results, walks[: len(results)], strict=True)),
            ),
        )


def _document_neighborhoods(
    seeded_traversals: Sequence[tuple[str, KnowledgeGraphTraversal]],
) -> dict[str, list[GraphResultNeighborhood]]:
    """Per document, which vector result reached it and the 2-hop slice that connects them.

    A relation with only one endpoint in the document (e.g. a cross-document ``LINKS_TO``)
    still belongs to that document's neighborhood -- it is how the result reached it. Requiring
    both endpoints would silently drop the connecting edge from both sides of the boundary.
    """
    related: dict[str, list[GraphResultNeighborhood]] = {}
    for result_id, traversal in seeded_traversals:
        nodes_by_key = {node.node_key: node for node in traversal.nodes}
        by_document: dict[str, list[GraphNodeRecord]] = {}
        for node in traversal.nodes:
            if node.document_id is None:
                continue
            by_document.setdefault(str(node.document_id), []).append(node)
        for key, doc_nodes in by_document.items():
            doc_node_keys = {node.node_key for node in doc_nodes}
            doc_relations = [
                relation
                for relation in traversal.relations
                if relation.source_node_key in doc_node_keys
                or relation.target_node_key in doc_node_keys
            ]
            boundary_keys = {
                other_key
                for relation in doc_relations
                for other_key in (relation.source_node_key, relation.target_node_key)
                if other_key not in doc_node_keys
            }
            neighborhood_nodes = [
                *doc_nodes,
                *(
                    nodes_by_key[boundary_key]
                    for boundary_key in boundary_keys
                    if boundary_key in nodes_by_key
                ),
            ]
            related.setdefault(key, []).append(
                GraphResultNeighborhood(
                    result_id=result_id,
                    nodes=tuple(compact_node(node) for node in neighborhood_nodes),
                    relations=tuple(compact_relation(relation) for relation in doc_relations),
                )
            )
    return related


def _summarise_documents(
    nodes: Sequence[GraphNodeRecord],
    seeded_traversals: Sequence[tuple[str, KnowledgeGraphTraversal]],
) -> tuple[GraphDocumentSummary, ...]:
    """Group traversal nodes by the document they belong to.

    Titles come from the DocumentVersion node and sections from Structure nodes; chunk
    nodes carry neither, which is why the grouping needs the graph rather than the
    vector payload. ``related_results`` replays, per document, which vector result
    reached it and the exact nodes/relations within its 2-hop walk that belong to it.
    """
    titles: dict[str, str] = {}
    sections: dict[str, list[str]] = {}
    order: list[str] = []
    for node in nodes:
        if node.document_id is None:
            continue
        key = str(node.document_id)
        if key not in sections:
            sections[key] = []
            order.append(key)
        if node.title is None:
            continue
        if node.node_kind == KnowledgeNodeKind.DOCUMENT_VERSION:
            titles.setdefault(key, node.title)
        elif node.node_kind == KnowledgeNodeKind.STRUCTURE and node.title not in sections[key]:
            sections[key].append(node.title)

    related = _document_neighborhoods(seeded_traversals)
    return tuple(
        GraphDocumentSummary(
            document_id=key,
            title=titles.get(key),
            sections=tuple(sections[key]),
            related_results=tuple(related.get(key, ())),
        )
        for key in order
    )
