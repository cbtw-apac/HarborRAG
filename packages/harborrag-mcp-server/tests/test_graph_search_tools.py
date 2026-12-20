"""The graph search tools: forwarded controls, refusals, schemas and output shapes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from harborrag_core.chunking import RelationType
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.retrieval import GraphPath, GraphTriplet
from harborrag_engine.tools.graph_search import (
    GraphPathSearchTool,
    GraphSubgraphSearchTool,
    GraphTripletSearchTool,
)
from harborrag_runtime.sdk import (
    GraphPathResponse,
    GraphSubgraphResponse,
    GraphTripletResponse,
)

pytestmark = pytest.mark.unit


def node(key: str, logical_id: str) -> GraphNodeRecord:
    """Return a source-entity node owned by one source scope."""
    return GraphNodeRecord(
        node_key=key,
        node_kind=KnowledgeNodeKind.SOURCE_ENTITY,
        entity_type=GraphEntityType.GENERIC_SOURCE_ITEM,
        logical_id=logical_id,
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id="tenant-1",
        source_scope_id="scope-1",
        title=logical_id,
    )


def edge(source: GraphNodeRecord, target: GraphNodeRecord) -> GraphEdgeRecord:
    """Return a source-declared ``links_to`` relation between two nodes."""
    return GraphEdgeRecord(
        relation_id="relation-1",
        relation_type=RelationType.LINKS_TO,
        source_node_key=source.node_key,
        target_node_key=target.node_key,
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id="tenant-1",
        source_scope_id="scope-1",
        source_relation_version="source-v1",
        source_explicit=True,
    )


def _graph_diagnostics(accepted_count: int) -> dict[str, object]:
    """A full ``GraphSearchDiagnostics``-shaped dict, matching what the real search emits."""
    return {
        "candidate_count": accepted_count,
        "accepted_count": accepted_count,
        "stale_count": 0,
        "unpublished_count": 0,
        "projection_truncated": False,
    }


class StaticGraphFacade:
    """Graph facade that records each request and answers with one fixed relation."""

    def __init__(self) -> None:
        self.source = node("node-a", "document-a")
        self.target = node("node-b", "document-b")
        self.relation = edge(self.source, self.target)
        self.calls: list[object] = []

    async def search_triplets(self, request):
        """Record the request and return the one triplet."""
        self.calls.append(request)
        return GraphTripletResponse(
            triplets=(
                GraphTriplet(
                    subject=self.source,
                    predicate=self.relation,
                    object=self.target,
                ),
            ),
            diagnostics=_graph_diagnostics(1),
        )

    async def find_paths(self, request):
        """Record the request and return the one path."""
        self.calls.append(request)
        return GraphPathResponse(
            paths=(GraphPath(nodes=(self.source, self.target), relations=(self.relation,)),),
            diagnostics=_graph_diagnostics(1),
        )

    async def expand_subgraph(self, request):
        """Record the request and return both nodes and their relation."""
        self.calls.append(request)
        return GraphSubgraphResponse(
            nodes=(self.source, self.target),
            relations=(self.relation,),
            diagnostics=_graph_diagnostics(2),
        )


def runtime():
    """Return a runtime whose graph facade is static, and that facade."""
    graph = StaticGraphFacade()
    return SimpleNamespace(graph=graph), graph


class _RaisingGraphFacade:
    async def search_triplets(self, request):
        raise RuntimeError("graph store unreachable")

    async def find_paths(self, request):
        raise RuntimeError("graph store unreachable")

    async def expand_subgraph(self, request):
        raise RuntimeError("graph store unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_cls,arguments,log_message",
    [
        (
            GraphTripletSearchTool,
            {"tenant_id": "demo", "subject": "document-a"},
            "graph_triplet_search backend raised during call",
        ),
        (
            GraphPathSearchTool,
            {"tenant_id": "demo", "start_node": "a", "end_node": "b"},
            "graph_path_search backend raised during call",
        ),
        (
            GraphSubgraphSearchTool,
            {"tenant_id": "demo", "start_node": "a"},
            "graph_subgraph_search backend raised during call",
        ),
    ],
)
async def test_graph_tool_backend_failure_returns_generic_error_but_logs_the_cause(
    tool_cls, arguments, log_message, caplog
) -> None:
    """The caller sees a generic backend failure; the log keeps the real cause."""
    harbor = SimpleNamespace(graph=_RaisingGraphFacade())

    with caplog.at_level("ERROR", logger="harborrag.mcp.tools.graph_search"):
        result = await tool_cls(runtime=harbor).call(arguments, principal_id="reader-1")

    assert result == {
        "ok": False,
        "error": "graph retrieval backend failed",
        "error_code": "backend_unavailable",
    }
    logged = [record for record in caplog.records if record.exc_info is not None]
    assert logged, "the real exception must be logged even though the caller sees a generic error"
    assert logged[0].getMessage().startswith("tool.call_failed error_type=RuntimeError")
    assert logged[0].__dict__["tool"] == log_message.split()[0]
    assert "graph store unreachable" in str(logged[0].exc_info[1])


@pytest.mark.asyncio
async def test_triplet_tool_forwards_access_and_predicate() -> None:
    """The caller and the predicate reach the graph request.

    Write-side bookkeeping never reaches the result.
    """
    harbor, graph = runtime()

    result = await GraphTripletSearchTool(runtime=harbor).call(
        {"tenant_id": "demo", "subject": "document-a", "predicate": "links_to"},
        principal_id="reader-1",
    )

    assert result["ok"] is True
    assert result["outcome"] == "matched"
    assert result["completion"] == {"complete": True, "reasons": []}
    request = graph.calls[0]
    assert request.access.principal_id == "reader-1"
    assert request.access.tenant_id == "demo"
    assert request.query.predicate == RelationType.LINKS_TO
    assert result["triplets"][0]["predicate"] == "links_to"
    assert result["triplets"][0]["relation"] == {
        "relation_id": "relation-1",
        "relation_type": "links_to",
        "source_node_key": "node-a",
        "target_node_key": "node-b",
        "origin": "source_declared",
        "source_scope_id": "scope-1",
    }
    assert result["triplets"][0]["subject"]["node_key"] == "node-a"
    assert "owner_id" not in result["triplets"][0]["subject"]
    assert "attributes" not in result["triplets"][0]["subject"]


@pytest.mark.asyncio
async def test_path_tool_forwards_bounds_direction_and_relationships() -> None:
    """Depth, path count, direction and relation types reach the path query."""
    harbor, graph = runtime()

    result = await GraphPathSearchTool(runtime=harbor).call(
        {
            "tenant_id": "demo",
            "start_node": "document-a",
            "end_node": "document-b",
            "relationship_types": ["links_to"],
            "max_depth": 3,
            "max_paths": 4,
            "direction": "both",
        },
        principal_id="reader-1",
    )

    assert result["ok"] is True
    assert result["outcome"] == "matched"
    query = graph.calls[0].query
    assert query.max_depth == 3
    assert query.max_paths == 4
    assert query.direction == "both"
    assert result["paths"][0]["nodes"][0]["node_key"] == "node-a"


@pytest.mark.asyncio
async def test_subgraph_tool_returns_canonical_nodes_and_relations() -> None:
    """The subgraph result carries the nodes and relations within the node bound."""
    harbor, graph = runtime()

    result = await GraphSubgraphSearchTool(runtime=harbor).call(
        {
            "tenant_id": "demo",
            "start_node": "document-a",
            "max_nodes": 2,
        },
        principal_id="reader-1",
    )

    assert result["ok"] is True
    assert result["completion"] == {"complete": True, "reasons": []}
    assert len(result["nodes"]) == 2
    assert len(result["relations"]) == 1
    assert graph.calls[0].query.max_nodes == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,arguments",
    [
        (GraphTripletSearchTool(), {"tenant_id": "demo"}),
        (
            GraphTripletSearchTool(),
            {"tenant_id": "demo", "predicate": "not-a-relation"},
        ),
        (
            GraphPathSearchTool(),
            {"tenant_id": "demo", "start_node": "same", "end_node": "same"},
        ),
        (
            GraphPathSearchTool(),
            {"tenant_id": "demo", "start_node": "a", "end_node": "b", "max_depth": 9},
        ),
        (GraphSubgraphSearchTool(), {"tenant_id": "demo", "start_node": "a", "max_nodes": 21}),
    ],
)
async def test_graph_tools_reject_invalid_direct_inputs(tool, arguments) -> None:
    """Each malformed argument set gets a failure result, not a search."""
    assert (await tool.call(arguments, principal_id="reader-1"))["ok"] is False


def test_graph_tool_schemas_are_strict_and_take_an_optional_tenant() -> None:
    """Each graph tool refuses unknown arguments and only narrows by ``tenant_id``."""
    for tool in (
        GraphTripletSearchTool,
        GraphPathSearchTool,
        GraphSubgraphSearchTool,
    ):
        schema = tool.spec.input_schema
        assert "tenant_id" in schema["properties"]
        assert "tenant_id" not in schema.get("required", [])
        assert schema["additionalProperties"] is False


def test_graph_tool_schemas_only_offer_projected_predicates() -> None:
    """The triplet tool offers only the predicates the projection emits.

    A reserved member never reaches the graph, so filtering on one would return an empty
    result the caller would misread as a genuine miss.
    """
    schema = GraphTripletSearchTool.spec.input_schema
    predicates = schema["properties"]["predicate"]["enum"]

    assert "links_to" in predicates
    for reserved in ("mentions", "child_of", "attached_to", "has_section"):
        assert reserved not in predicates


def test_path_search_defaults_to_an_undirected_walk() -> None:
    """Path search walks both directions by default.

    ``(:Chunk)-[:SUPPORTS]->(:Structure)`` points into the spine while ``CONTAINS`` points
    down it, so an outgoing-only default cannot reach a chunk's own document.
    """
    schema = GraphPathSearchTool.spec.input_schema

    assert schema["properties"]["direction"]["default"] == "both"


@pytest.mark.asyncio
async def test_graph_tool_success_and_failure_outputs_match_output_schema() -> None:
    """Both the success and the failure result match each tool's output schema."""
    from jsonschema.validators import validator_for

    harbor, _ = runtime()
    cases = [
        (
            GraphTripletSearchTool,
            {"tenant_id": "demo", "subject": "document-a"},
            {"tenant_id": "demo"},
        ),
        (
            GraphPathSearchTool,
            {"tenant_id": "demo", "start_node": "document-a", "end_node": "document-b"},
            {"tenant_id": "demo", "start_node": "same", "end_node": "same"},
        ),
        (
            GraphSubgraphSearchTool,
            {"tenant_id": "demo", "start_node": "document-a"},
            {"tenant_id": "demo", "start_node": "a", "max_nodes": 21},
        ),
    ]
    for tool_cls, success_arguments, failure_arguments in cases:
        output_schema = tool_cls.spec.output_schema
        validator_type = validator_for(output_schema)
        validator_type.check_schema(output_schema)
        validator = validator_type(output_schema)

        success = await tool_cls(runtime=harbor).call(success_arguments, principal_id="reader-1")
        validator.validate(success)

        failure = await tool_cls().call(failure_arguments, principal_id="reader-1")
        validator.validate(failure)
