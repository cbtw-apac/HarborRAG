"""MCP graph tools and ``find_entities`` refuse as forbidden without touching any store."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from acl_support import reader_callers, tenant_reader
from fastmcp.exceptions import ToolError

from harborrag_core.contracts.errors import GraphSearchClosedError
from harborrag_core.contracts.tools import ToolInvocationContext
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import (
    FakeEmbedClient,
    RecordingStore,
    policy,
    reader_access,
    resources,
)
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.server import McpServer, _tool_handler
from harborrag_runtime.retrieval.facades import GraphFacade, KnowledgeFacade, RetrievalFacade

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"


class _Owner:
    """The owner the reader facades open their retrieval service through.

    Args:
        service: The retrieval service every facade shares.
    """

    def __init__(self, service: RuntimeRetrievalService) -> None:
        self._service = service

    async def _retrieval_service(self) -> RuntimeRetrievalService:
        """Return the shared service."""
        return self._service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        pytest.param("graph_triplet_search", {"subject": "node-alpha"}, id="graph_triplet_search"),
        pytest.param(
            "graph_path_search",
            {"start_node": "node-alpha", "end_node": "node-beta"},
            id="graph_path_search",
        ),
        pytest.param(
            "graph_subgraph_search", {"start_node": "node-alpha"}, id="graph_subgraph_search"
        ),
        pytest.param(
            "resolve_graph_nodes",
            {"selector": {"kind": "node_key", "value": "node-alpha"}},
            id="resolve_graph_nodes",
        ),
        pytest.param("find_entities", {"query": "who reviews round 2"}, id="find_entities"),
    ],
)
async def test_graph_tools_refused_and_store_untouched(
    tool: str, arguments: dict[str, object]
) -> None:
    """A whole-tenant reader's graph tool call is refused as forbidden and reaches no store.

    The tool runs over the real facades and retrieval service. The refusal sits in both the
    graph facade and the service, so the first mutant restores the old body at both layers.
    The registry raises ``GraphSearchClosedError`` itself, so a call that fails for any
    other reason, such as broken argument parsing, does not pass for the refusal, and the
    MCP handler reports it as ``forbidden: forbidden``.

    Mutants killed: a graph tool reaching the store through the facade; the tool fails for
    another reason; the refusal swallowed by the tool as a backend failure.
    """
    embed = FakeEmbedClient()
    graph, topology, summaries, entities = (RecordingStore() for _ in range(4))
    service = RuntimeRetrievalService(
        resources=replace(
            resources(embed=embed, graph=graph),
            topology_repository=topology,
            summary_repository=summaries,
            entity_summary_search=entities,
        ),
        policy=policy(),
    )
    owner = _Owner(service)
    runtime = SimpleNamespace(
        retrieval=RetrievalFacade(owner),
        graph=GraphFacade(owner),
        knowledge=KnowledgeFacade(owner),
    )
    access = reader_access(TENANT)
    reader = tenant_reader(TENANT)
    registry = McpServer(runtime=runtime, audit=McpAuditLog(), access=reader.service)  # type: ignore[arg-type]

    with pytest.raises(GraphSearchClosedError):
        await registry.call_tool(
            tool, {"tenant_id": TENANT, **arguments}, context=ToolInvocationContext(access=access)
        )
    with pytest.raises(ToolError) as raised:
        await _tool_handler(registry, tool, reader_callers(reader))(**arguments)

    assert str(raised.value) == "forbidden: forbidden"
    assert [entry["error_type"] for entry in registry.audit.entries[1::2]] == [
        "GraphSearchClosedError",
        "GraphSearchClosedError",
    ]
    assert graph.calls == []
    assert topology.calls == []
    assert summaries.calls == []
    assert entities.calls == []
    assert embed.requests == []
