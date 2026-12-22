"""Subgraph expansion one hop per round trip from a single resolved start node."""

from __future__ import annotations

import pytest

from harborrag_core.ingestion import (
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.retrieval import GraphAccessScope, GraphSubgraphQuery
from harborrag_core.schemas.storage import StorageOperationContext

from .fakes import FakeFalkorDBClient, FakeQueryResult, HeaderItem
from .test_knowledge import nodes, relation, repository

pytestmark = pytest.mark.unit

READABLE = GraphAccessScope(document_ids=("document-1",))


@pytest.mark.asyncio
async def test_expand_subgraph_walks_one_hop_at_a_time_instead_of_variable_length() -> None:
    """Expand one hop per round trip so cost scales with max_nodes, not max_depth.

    A single ``MATCH ...-[*1..max_depth]-...`` enumerates nearly every walk up to
    max_depth before it can sort and LIMIT, which times out on a densely connected
    tenant. One round trip resolves the start, then one reads the single level allowed.
    """
    client = FakeFalkorDBClient()
    document, section = nodes()
    client.read_results = [
        FakeQueryResult([HeaderItem("node")], [[document.model_dump(mode="json")]]),
        FakeQueryResult(
            [HeaderItem("relation"), HeaderItem("related")],
            [[relation().model_dump(mode="json"), section.model_dump(mode="json")]],
        ),
    ]

    result = await repository(client).expand_subgraph(
        GraphSubgraphQuery(
            start_node="node-document", max_depth=1, max_nodes=10, access_scope=READABLE
        ),
        context=StorageOperationContext.system("tenant-1"),
    )

    assert len(client.read_calls) == 2
    for statement, _ in client.read_calls:
        assert "*1.." not in statement
    assert {node.node_key for node in result.nodes} == {"node-document", "node-section"}
    assert len(result.relations) == 1
    assert result.truncated is False


@pytest.mark.asyncio
async def test_expand_subgraph_stops_once_max_nodes_is_reached() -> None:
    """Query no further level once max_nodes is reached, whatever max_depth allows."""
    client = FakeFalkorDBClient()
    document, section = nodes()
    client.read_results = [
        FakeQueryResult([HeaderItem("node")], [[document.model_dump(mode="json")]]),
        FakeQueryResult(
            [HeaderItem("relation"), HeaderItem("related")],
            [[relation().model_dump(mode="json"), section.model_dump(mode="json")]],
        ),
    ]

    result = await repository(client).expand_subgraph(
        GraphSubgraphQuery(
            start_node="node-document", max_depth=5, max_nodes=2, access_scope=READABLE
        ),
        context=StorageOperationContext.system("tenant-1"),
    )

    assert len(client.read_calls) == 2
    assert len(result.nodes) == 2
    assert result.truncated is True


def _colliding_title_nodes() -> tuple[GraphNodeRecord, GraphNodeRecord]:
    """Return two nodes whose lower-cased titles collide.

    A start_node value falls back to the title tier when it matches neither node_key
    nor logical_id.
    """
    base = {
        "node_kind": KnowledgeNodeKind.STRUCTURE,
        "entity_type": GraphEntityType.SECTION,
        "ownership_scope": GraphOwnershipScope.DOCUMENT_VERSION,
        "owner_id": "tenant-1",
        "document_id": "document-1",
        "document_version_id": "version-1",
        "source_scope_id": "scope-1",
    }
    return (
        GraphNodeRecord(node_key="node-ops-a", logical_id="section-a", title="Ops", **base),
        GraphNodeRecord(node_key="node-ops-b", logical_id="section-b", title="OPS", **base),
    )


@pytest.mark.asyncio
async def test_expand_subgraph_resolves_start_node_to_a_single_row() -> None:
    """Cut each start-resolution tier to one row with ORDER BY and LIMIT 1.

    ``max_nodes`` bounds the traversal frontier, not how many candidate start nodes
    seed it, so the tier must not use ``LIMIT $max_nodes``.
    """
    client = FakeFalkorDBClient()
    node_a, _node_b = _colliding_title_nodes()
    client.read_results = [
        FakeQueryResult([HeaderItem("node")], [[node_a.model_dump(mode="json")]]),
        FakeQueryResult([HeaderItem("relation"), HeaderItem("related")], []),
    ]

    result = await repository(client).expand_subgraph(
        GraphSubgraphQuery(start_node="Ops", max_depth=1, max_nodes=10, access_scope=READABLE),
        context=StorageOperationContext.system("tenant-1"),
    )

    start_statement, start_parameters = client.read_calls[0]
    assert "node.node_key\n        LIMIT 1" in start_statement
    assert "max_nodes" not in start_parameters
    assert start_parameters["authorized_document_ids"] == ["document-1"]
    assert start_statement.index("$authorized_document_ids") < start_statement.index("LIMIT 1")
    assert {node.node_key for node in result.nodes} == {"node-ops-a"}


@pytest.mark.asyncio
async def test_expand_subgraph_rejects_multiple_start_row_matches() -> None:
    """Fail loudly when start resolution returns more than one row.

    Seeding the frontier with every colliding node would hide a regression of the
    ORDER BY and LIMIT 1 cut.
    """
    client = FakeFalkorDBClient()
    node_a, node_b = _colliding_title_nodes()
    client.read_results = [
        FakeQueryResult(
            [HeaderItem("node")],
            [[node_a.model_dump(mode="json")], [node_b.model_dump(mode="json")]],
        ),
    ]

    with pytest.raises(AssertionError):
        await repository(client).expand_subgraph(
            GraphSubgraphQuery(start_node="Ops", max_depth=1, max_nodes=10, access_scope=READABLE),
            context=StorageOperationContext.system("tenant-1"),
        )
