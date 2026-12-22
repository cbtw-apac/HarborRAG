"""The graph tools and ``find_entities`` refuse as forbidden inside, without touching any store.

MCP neither lists nor runs these tools while they are closed under ACL, so the tests drive
them through the engine's tool invoker. The refusal inside them is what still stands
when MCP serves them again.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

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
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.dispatcher import ToolInvoker
from harborrag_engine.tools.references import KnowledgeReferenceStore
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
    The invoker raises ``GraphSearchClosedError`` itself, so a call that fails for any
    other reason, such as broken argument parsing, does not pass for the refusal.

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
    invoker = ToolInvoker(build_reader_tool_catalog(runtime, KnowledgeReferenceStore()))  # type: ignore[arg-type]

    with pytest.raises(GraphSearchClosedError):
        await invoker.invoke(
            tool,
            {"tenant_id": TENANT, **arguments},
            context=ToolInvocationContext(access=reader_access(TENANT)),
        )

    assert graph.calls == []
    assert topology.calls == []
    assert summaries.calls == []
    assert entities.calls == []
    assert embed.requests == []
