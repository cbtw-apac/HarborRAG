"""Triplet, path, and subgraph retrieval tools.

Schemas live beside the shared reader catalog so every MCP client discovers
the same descriptions and validation rules.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from harborrag_core.chunking import RelationType
from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.contracts.reader import (
    GraphPathRequest,
    GraphSubgraphRequest,
    GraphTripletRequest,
)
from harborrag_core.contracts.tools import ToolBehavior, ToolInvocationContext
from harborrag_core.retrieval import (
    GraphDirection,
    GraphPathQuery,
    GraphSubgraphQuery,
    GraphTripletQuery,
    compact_node,
    compact_path,
    compact_relation,
    compact_triplet,
)
from harborrag_engine.tools.base import MAX_TOOL_RESULTS
from harborrag_engine.tools.retrieval_schemas import (
    GRAPH_PATH_DESCRIPTION,
    GRAPH_SUBGRAPH_DESCRIPTION,
    GRAPH_TRIPLET_DESCRIPTION,
    graph_path_schema,
    graph_subgraph_schema,
    graph_triplet_schema,
)

from .base import BaseTool, ToolSpec
from .failures import ToolErrorCode, failure, invalid_arguments
from .graph_search_support import (
    COMPLETION_SCHEMA,
    backend_failure,
    completion,
    direction,
    node_selector,
)
from .graph_search_support import (
    relations as parse_relations,
)
from .output_schemas import (
    GRAPH_SEARCH_DIAGNOSTICS_SCHEMA,
    NODE_SCHEMA,
    PATH_SCHEMA,
    RELATION_SCHEMA,
    TRIPLET_SCHEMA,
)
from .retrieval_inputs import (
    TENANT_PROPERTY,
    access,
    integer,
    optional_text,
    success_or_failure_schema,
    text,
)

if TYPE_CHECKING:
    from harborrag_core.ports.reader import GraphReader, ReaderServices

logger = logging.getLogger("harborrag.engine.tools.graph_search")
_MAX_RESULTS = MAX_TOOL_RESULTS
_MAX_PATHS = 5
_MAX_PILOT_DEPTH = 4
_MAX_SUBGRAPH_EDGES = 40


@dataclass(slots=True)
class GraphTripletSearchTool(BaseTool):
    """Search graph triplets around entities."""

    runtime: ReaderServices | None = None
    graph_reader: GraphReader | None = None
    spec = ToolSpec(
        "graph_triplet_search",
        GRAPH_TRIPLET_DESCRIPTION,
        graph_triplet_schema(max_results=_MAX_RESULTS, tenant=TENANT_PROPERTY),
        output_schema=success_or_failure_schema(
            {
                "type": "object",
                "required": ["ok", "outcome", "triplets", "diagnostics", "completion"],
                "properties": {
                    "ok": {"const": True},
                    "outcome": {
                        "type": "string",
                        "enum": ["matched", "no_match_within_bounds"],
                    },
                    "triplets": {
                        "type": "array",
                        "items": TRIPLET_SCHEMA,
                        "maxItems": _MAX_RESULTS,
                    },
                    "diagnostics": GRAPH_SEARCH_DIAGNOSTICS_SCHEMA,
                    "completion": COMPLETION_SCHEMA,
                },
                "additionalProperties": False,
            }
        ),
        behavior=ToolBehavior(read_only=True, idempotent=True),
    )

    async def call(
        self,
        arguments: dict[str, object],
        *,
        principal_id: str,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Return triplets matching the entity and relationship filters."""
        if context is not None and principal_id != context.access.principal_id:
            raise PermissionError("tool principal does not match invocation context")
        try:
            predicate_value = optional_text(arguments, "predicate")
            subject = optional_text(arguments, "subject")
            object_value = optional_text(arguments, "object")
            request = GraphTripletRequest(
                access=access(arguments, principal_id),
                query=GraphTripletQuery(
                    subject=node_selector(subject) if subject is not None else None,
                    predicate=(
                        RelationType(predicate_value) if predicate_value is not None else None
                    ),
                    object=node_selector(object_value) if object_value is not None else None,
                    limit=integer(
                        arguments,
                        "limit",
                        10,
                        minimum=1,
                        maximum=_MAX_RESULTS,
                    ),
                ),
            )
        except (HarborValidationError, ValueError) as exc:
            return invalid_arguments("graph_triplet_search", exc, logger)
        graph = self.graph_reader or (self.runtime.graph if self.runtime is not None else None)
        if graph is None:
            return failure(
                "graph retrieval backend is not configured", ToolErrorCode.NOT_CONFIGURED
            )
        try:
            response = await graph.search_triplets(request)
        except Exception as exc:
            return backend_failure(
                "graph_triplet_search", exc, narrow="by adding a subject or object, or lower limit"
            )
        diagnostics = response.diagnostics
        return {
            "ok": True,
            "outcome": "matched" if response.triplets else "no_match_within_bounds",
            "triplets": [compact_triplet(item) for item in response.triplets],
            "diagnostics": diagnostics,
            "completion": completion(diagnostics),
        }


@dataclass(slots=True)
class GraphPathSearchTool(BaseTool):
    """Search graph paths between two entities."""

    runtime: ReaderServices | None = None
    graph_reader: GraphReader | None = None
    spec = ToolSpec(
        "graph_path_search",
        GRAPH_PATH_DESCRIPTION,
        graph_path_schema(
            max_results=_MAX_PATHS,
            max_depth=_MAX_PILOT_DEPTH,
            tenant=TENANT_PROPERTY,
        ),
        output_schema=success_or_failure_schema(
            {
                "type": "object",
                "required": [
                    "ok",
                    "outcome",
                    "paths",
                    "diagnostics",
                    "completion",
                ],
                "properties": {
                    "ok": {"const": True},
                    "outcome": {
                        "type": "string",
                        "enum": [
                            "matched",
                            "no_path_within_bounds",
                            "start_node_not_found",
                            "end_node_not_found",
                            "both_nodes_not_found",
                        ],
                    },
                    "paths": {
                        "type": "array",
                        "items": PATH_SCHEMA,
                        "maxItems": _MAX_PATHS,
                    },
                    "diagnostics": GRAPH_SEARCH_DIAGNOSTICS_SCHEMA,
                    "completion": COMPLETION_SCHEMA,
                },
                "additionalProperties": False,
            }
        ),
        behavior=ToolBehavior(read_only=True, idempotent=True),
    )

    async def call(
        self,
        arguments: dict[str, object],
        *,
        principal_id: str,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Return the paths found between the two entities."""
        if context is not None and principal_id != context.access.principal_id:
            raise PermissionError("tool principal does not match invocation context")
        try:
            query = GraphPathQuery(
                start_node=node_selector(text(arguments, "start_node")),
                end_node=node_selector(text(arguments, "end_node")),
                relationship_types=parse_relations(arguments),
                max_depth=integer(
                    arguments,
                    "max_depth",
                    4,
                    minimum=1,
                    maximum=_MAX_PILOT_DEPTH,
                ),
                max_paths=integer(
                    arguments,
                    "max_paths",
                    _MAX_PATHS,
                    minimum=1,
                    maximum=_MAX_PATHS,
                ),
                direction=direction(arguments, GraphDirection.BOTH),
            )
            request = GraphPathRequest(access=access(arguments, principal_id), query=query)
        except (HarborValidationError, ValueError) as exc:
            return invalid_arguments("graph_path_search", exc, logger)
        graph = self.graph_reader or (self.runtime.graph if self.runtime is not None else None)
        if graph is None:
            return failure(
                "graph retrieval backend is not configured", ToolErrorCode.NOT_CONFIGURED
            )
        try:
            response = await graph.find_paths(request)
        except Exception as exc:
            return backend_failure(
                "graph_path_search", exc, narrow="max_depth, max_paths or relationship_types"
            )
        diagnostics = response.diagnostics
        outcome = response.outcome or ("matched" if response.paths else "no_path_within_bounds")
        return {
            "ok": True,
            "outcome": outcome,
            "paths": [compact_path(item) for item in response.paths],
            "diagnostics": diagnostics,
            "completion": completion(diagnostics),
        }


@dataclass(slots=True)
class GraphSubgraphSearchTool(BaseTool):
    """Search the graph neighbourhood of entities."""

    runtime: ReaderServices | None = None
    graph_reader: GraphReader | None = None
    spec = ToolSpec(
        "graph_subgraph_search",
        GRAPH_SUBGRAPH_DESCRIPTION,
        graph_subgraph_schema(
            max_results=_MAX_RESULTS,
            max_depth=_MAX_PILOT_DEPTH,
            tenant=TENANT_PROPERTY,
        ),
        output_schema=success_or_failure_schema(
            {
                "type": "object",
                "required": [
                    "ok",
                    "outcome",
                    "nodes",
                    "relations",
                    "diagnostics",
                    "completion",
                ],
                "properties": {
                    "ok": {"const": True},
                    "outcome": {
                        "type": "string",
                        "enum": ["matched", "no_match_within_bounds"],
                    },
                    "nodes": {
                        "type": "array",
                        "items": NODE_SCHEMA,
                        "maxItems": _MAX_RESULTS,
                    },
                    "relations": {
                        "type": "array",
                        "items": RELATION_SCHEMA,
                        "maxItems": _MAX_SUBGRAPH_EDGES,
                    },
                    "diagnostics": GRAPH_SEARCH_DIAGNOSTICS_SCHEMA,
                    "completion": COMPLETION_SCHEMA,
                },
                "additionalProperties": False,
            }
        ),
        behavior=ToolBehavior(read_only=True, idempotent=True),
    )

    async def call(
        self,
        arguments: dict[str, object],
        *,
        principal_id: str,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Return the subgraph around the entities."""
        if context is not None and principal_id != context.access.principal_id:
            raise PermissionError("tool principal does not match invocation context")
        try:
            query = GraphSubgraphQuery(
                start_node=node_selector(text(arguments, "start_node")),
                relationship_types=parse_relations(arguments),
                max_depth=integer(
                    arguments,
                    "max_depth",
                    2,
                    minimum=1,
                    maximum=_MAX_PILOT_DEPTH,
                ),
                max_nodes=integer(
                    arguments,
                    "max_nodes",
                    _MAX_RESULTS,
                    minimum=1,
                    maximum=_MAX_RESULTS,
                ),
                direction=direction(arguments, GraphDirection.BOTH),
            )
            request = GraphSubgraphRequest(
                access=access(arguments, principal_id),
                query=query,
            )
        except (HarborValidationError, ValueError) as exc:
            return invalid_arguments("graph_subgraph_search", exc, logger)
        graph = self.graph_reader or (self.runtime.graph if self.runtime is not None else None)
        if graph is None:
            return failure(
                "graph retrieval backend is not configured", ToolErrorCode.NOT_CONFIGURED
            )
        try:
            response = await graph.expand_subgraph(request)
        except Exception as exc:
            return backend_failure(
                "graph_subgraph_search", exc, narrow="max_depth, max_nodes or relationship_types"
            )
        relations = [compact_relation(item) for item in response.relations]
        edge_truncated = len(relations) > _MAX_SUBGRAPH_EDGES
        diagnostics = dict(response.diagnostics)
        diagnostics["projection_truncated"] = bool(
            diagnostics.get("projection_truncated") or edge_truncated
        )
        return {
            "ok": True,
            "outcome": "matched" if response.nodes else "no_match_within_bounds",
            "nodes": [compact_node(item) for item in response.nodes],
            "relations": relations[:_MAX_SUBGRAPH_EDGES],
            "diagnostics": diagnostics,
            "completion": completion(
                diagnostics,
                extra_reasons=("edge_limit",) if edge_truncated else (),
            ),
        }
