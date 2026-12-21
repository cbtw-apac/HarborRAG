"""Canonical retrieval input schema builders for the shared read-tool catalog.

These builders are the single definition of the retrieval tool surface. The MCP server
renders the same schemas under its own policy bounds and never restates them.
"""

from __future__ import annotations

import copy

from harborrag_core.chunking import PROJECTED_RELATION_TYPES
from harborrag_core.domain.validation import MAX_TENANT_ID_LENGTH
from harborrag_core.retrieval import GraphDirection
from harborrag_core.topology.search import RetrievalMode
from harborrag_engine.retrieval import RetrievalLane
from harborrag_engine.retrieval.evidence_filters import evidence_filters_schema

from .access_arguments import NARROWING_PROPERTIES
from .base import MAX_TOOL_RESULTS

_TENANT = {"type": "string", "minLength": 1, "maxLength": MAX_TENANT_ID_LENGTH}
_RELATIONS = [item.value for item in PROJECTED_RELATION_TYPES]
"""Only the predicates the projection emits; a reserved one could never match."""
_DIRECTIONS = [item.value for item in GraphDirection]
_DEFAULT_MAX_RESULTS = MAX_TOOL_RESULTS

_SELECTOR_HINT = (
    "Node selectors accept a chunk_id or document_id from vector_search, a source item "
    "id or issue key (e.g. 'jira://DEMO/DEMO-123' or 'DEMO-123'), a node_key from an "
    "earlier graph result, or an exact full title shared by few nodes. Titles are never "
    "matched partially."
)
"""How a caller gets a node selector, repeated in each graph tool's description.

It is the only text that says so, and a model may not read a description it does not call.
"""


def _relationship_types() -> dict[str, object]:
    return {
        "type": "array",
        "items": {"type": "string", "enum": list(_RELATIONS)},
        "uniqueItems": True,
        "default": [],
    }


def vector_search_schema(
    *,
    max_results: int = _DEFAULT_MAX_RESULTS,
    tenant: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return the ``vector_search`` input schema.

    ``filters`` is rendered from the provisioned payload indexes, so a caller sees the keys
    that are fast to filter on, and an unknown key fails validation instead of becoming a
    full payload scan. ``tenant_id`` is not among them. ``project_ids`` and ``source_ids``
    narrow the search to named projects and sources before it runs. ``mode`` offers
    ``flat`` alone and there is no graph observation, because graph reads are closed under
    ACL until the graph filter lands.

    Args:
        max_results: Largest ``top_k`` a caller may ask for.
        tenant: Schema of the optional ``tenant_id`` argument; when ``None``, a string of
            1 to 128 characters.

    Returns:
        The schema, with only ``query`` required.
    """
    return {
        "type": "object",
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "minLength": 1},
            "tenant_id": dict(tenant or _TENANT),
            **{name: copy.deepcopy(schema) for name, schema in NARROWING_PROPERTIES.items()},
            "top_k": {"type": "integer", "minimum": 1, "maximum": max_results, "default": 5},
            "lane": {
                "type": "string",
                "enum": [item.value for item in RetrievalLane],
                "default": RetrievalLane.HYBRID.value,
            },
            "filters": evidence_filters_schema(),
            "mode": {
                "type": "string",
                "enum": [RetrievalMode.FLAT.value],
                "default": RetrievalMode.FLAT.value,
            },
            "include_content": {"type": "boolean", "default": True},
            "score_threshold": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "default": 0.0,
                "description": (
                    "Drop results whose relevance is below this. Relevance is the "
                    "dense cosine similarity to the query (0 when negative), on the "
                    "dense and hybrid lanes alike; it is not the rank-fusion score, "
                    "whose top hit is near 1.0 however poor the match. The sparse "
                    "(BM25) lane measures no comparable similarity, reports null "
                    "relevance, and rejects a non-zero threshold. Results with null "
                    "relevance are dropped by any non-zero threshold."
                ),
            },
        },
        "additionalProperties": False,
    }


def graph_triplet_schema(
    *,
    max_results: int = _DEFAULT_MAX_RESULTS,
    tenant: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return the ``graph_triplet_search`` input schema.

    Args:
        max_results: Largest ``limit`` a caller may ask for.
        tenant: Schema of the optional ``tenant_id`` argument; when ``None``, a string of
            1 to 128 characters.

    Returns:
        The schema, which needs at least one of ``subject``, ``predicate`` and ``object``.
    """
    return {
        "type": "object",
        "properties": {
            "tenant_id": dict(tenant or _TENANT),
            "subject": {"type": "string", "minLength": 1},
            "predicate": {"type": "string", "enum": list(_RELATIONS)},
            "object": {"type": "string", "minLength": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": max_results, "default": 10},
        },
        "anyOf": [
            {"required": ["subject"]},
            {"required": ["predicate"]},
            {"required": ["object"]},
        ],
        "additionalProperties": False,
    }


def graph_path_schema(
    *,
    max_results: int = _DEFAULT_MAX_RESULTS,
    max_depth: int = 8,
    tenant: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return the ``graph_path_search`` input schema.

    Args:
        max_results: Largest ``max_paths`` a caller may ask for.
        max_depth: Largest ``max_depth`` a caller may ask for.
        tenant: Schema of the optional ``tenant_id`` argument; when ``None``, a string of
            1 to 128 characters.

    Returns:
        The schema, with ``start_node`` and ``end_node`` required.
    """
    return {
        "type": "object",
        "required": ["start_node", "end_node"],
        "properties": {
            "tenant_id": dict(tenant or _TENANT),
            "start_node": {"type": "string", "minLength": 1},
            "end_node": {"type": "string", "minLength": 1},
            "relationship_types": _relationship_types(),
            "max_depth": {
                "type": "integer",
                "minimum": 1,
                "maximum": max_depth,
                "default": min(4, max_depth),
            },
            "max_paths": {
                "type": "integer",
                "minimum": 1,
                "maximum": max_results,
                "default": min(10, max_results),
            },
            "direction": {
                "type": "string",
                "enum": list(_DIRECTIONS),
                "default": GraphDirection.BOTH.value,
            },
        },
        "additionalProperties": False,
    }


def graph_subgraph_schema(
    *,
    max_results: int = _DEFAULT_MAX_RESULTS,
    max_depth: int = 8,
    tenant: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return the ``graph_subgraph_search`` input schema.

    Args:
        max_results: Largest ``max_nodes`` a caller may ask for, also its default.
        max_depth: Largest ``max_depth`` a caller may ask for.
        tenant: Schema of the optional ``tenant_id`` argument; when ``None``, a string of
            1 to 128 characters.

    Returns:
        The schema, with ``start_node`` required.
    """
    return {
        "type": "object",
        "required": ["start_node"],
        "properties": {
            "tenant_id": dict(tenant or _TENANT),
            "start_node": {"type": "string", "minLength": 1},
            "relationship_types": _relationship_types(),
            "max_depth": {
                "type": "integer",
                "minimum": 1,
                "maximum": max_depth,
                "default": min(2, max_depth),
            },
            "max_nodes": {
                "type": "integer",
                "minimum": 1,
                "maximum": max_results,
                "default": max_results,
            },
            "direction": {
                "type": "string",
                "enum": list(_DIRECTIONS),
                "default": GraphDirection.BOTH.value,
            },
        },
        "additionalProperties": False,
    }


GRAPH_TRIPLET_DESCRIPTION = (
    f"Find active subject-predicate-object records in the tenant knowledge graph. {_SELECTOR_HINT}"
)
GRAPH_PATH_DESCRIPTION = (
    f"Find the shortest active graph paths between two tenant-scoped nodes. Defaults to an "
    f"undirected walk, because the spine is not uniformly directed. {_SELECTOR_HINT}"
)
GRAPH_SUBGRAPH_DESCRIPTION = (
    f"Expand an active tenant-scoped graph neighborhood from one known node. {_SELECTOR_HINT}"
)
