"""The FalkorDB graph refuses a read without the caller's access scope."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_adapters.repositories.graph.falkordb.knowledge_support import (
    access_parameters,
    access_predicate,
)
from harborrag_core.chunking import RelationType
from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.ports.indexing import GRAPH_ACCESS_REQUIRED_MESSAGE
from harborrag_core.retrieval import (
    GraphAccessScope,
    GraphNodeResolutionQuery,
    GraphNodeSelectorKind,
    GraphPathQuery,
    GraphSubgraphQuery,
    GraphTripletQuery,
)
from harborrag_core.storage import StorageOperationContext

from .fakes import FakeFalkorDBClient, FakeQueryResult, HeaderItem

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CONTEXT = StorageOperationContext.system("tenant-acl")
LISTED = GraphAccessScope(document_ids=("document-readable",), source_scope_ids=("scope-readable",))
REFUSED_SCOPES = pytest.mark.parametrize(
    "scope",
    [None, GraphAccessScope(tenant_shared=True)],
    ids=["none", "tenant_shared"],
)

type _Read = Callable[[FalkorKnowledgeGraphRepository, GraphAccessScope | None], Awaitable[object]]
"""One graph read other than ``traverse``, called with the scope under test."""

OTHER_READS: dict[str, _Read] = {
    "search_triplets": lambda repository, scope: repository.search_triplets(
        GraphTripletQuery(predicate=RelationType.CONTAINS, access_scope=scope), context=CONTEXT
    ),
    "find_paths": lambda repository, scope: repository.find_paths(
        GraphPathQuery(start_node="node-a", end_node="node-b", access_scope=scope),
        context=CONTEXT,
    ),
    "expand_subgraph": lambda repository, scope: repository.expand_subgraph(
        GraphSubgraphQuery(start_node="node-a", access_scope=scope), context=CONTEXT
    ),
    "resolve_nodes": lambda repository, scope: repository.resolve_nodes(
        GraphNodeResolutionQuery(
            selector_kind=GraphNodeSelectorKind.NODE_KEY, value="node-a", access_scope=scope
        ),
        context=CONTEXT,
    ),
}
"""Every graph read besides ``traverse``, keyed by its method name."""


class _RecordingFactory:
    """Tenant graph client factory that keeps every client it opens.

    Each client answers one read with no paths, so a read that should not have run
    shows up in ``read_calls`` rather than as an error.

    Attributes:
        clients: Every client created, in order.
    """

    clients: list[FakeFalkorDBClient]

    def __init__(self) -> None:
        self.clients = []

    def create(self, graph_name: str, *, readonly: bool) -> FakeFalkorDBClient:
        """Open a recording client for ``graph_name``."""
        del graph_name, readonly
        client = FakeFalkorDBClient()
        client.read_results = [_no_paths()]
        self.clients.append(client)
        return client


def _no_paths() -> FakeQueryResult:
    """Return a traversal read that found no path."""
    return FakeQueryResult([HeaderItem("path_nodes"), HeaderItem("path_relations")], [])


def _flat(statement: str) -> str:
    """Return ``statement`` with every run of whitespace folded to one space."""
    return " ".join(statement.split())


@REFUSED_SCOPES
def test_access_parameters_refuses_missing_and_tenant_shared(
    scope: GraphAccessScope | None,
) -> None:
    """Kills ``None`` or a tenant-shared scope read as an unfiltered read, as before."""
    with pytest.raises(HarborAccessFilterRequiredError) as raised:
        access_parameters(scope)

    assert str(raised.value) == GRAPH_ACCESS_REQUIRED_MESSAGE


def test_the_access_predicate_has_no_unrestricted_disjunct() -> None:
    """Kills the unrestricted disjunct reopened by a parameter."""
    assert "unrestricted" not in access_predicate("node")
    assert not any("unrestricted" in key for key in access_parameters(LISTED))


@REFUSED_SCOPES
@pytest.mark.asyncio
async def test_traverse_without_scope_refused_before_any_query(
    scope: GraphAccessScope | None,
) -> None:
    """Kills the refusal placed after ``database_for`` opens a tenant client, or after ``read``."""
    factory = _RecordingFactory()
    repository = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(tenant_isolation=True), client_factory=factory
    )

    with pytest.raises(HarborAccessFilterRequiredError):
        await repository.traverse(
            "chunk-1",
            max_depth=2,
            max_nodes=10,
            direction="both",
            access_scope=scope,
            context=CONTEXT,
        )

    assert [call for client in factory.clients for call in client.read_calls] == []
    assert factory.clients == []


@REFUSED_SCOPES
@pytest.mark.parametrize("read", sorted(OTHER_READS))
@pytest.mark.asyncio
async def test_every_other_read_without_scope_refused_before_any_client(
    read: str, scope: GraphAccessScope | None
) -> None:
    """Kills a read that opens its tenant client before the refusal."""
    factory = _RecordingFactory()
    repository = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(tenant_isolation=True), client_factory=factory
    )

    with pytest.raises(HarborAccessFilterRequiredError):
        await OTHER_READS[read](repository, scope)

    assert [call for client in factory.clients for call in client.read_calls] == []
    assert factory.clients == []


@pytest.mark.asyncio
async def test_traverse_applies_the_access_predicate_to_every_path_node_and_relation() -> None:
    """Kills the scope required but not applied to a path node or relation, or its IDs unbound."""
    client = FakeFalkorDBClient()
    client.read_results = [_no_paths()]
    repository = FalkorKnowledgeGraphRepository(FalkorDBGraphConfig(), client=client)

    await repository.traverse(
        "chunk-1",
        max_depth=2,
        max_nodes=10,
        direction="both",
        access_scope=LISTED,
        context=CONTEXT,
    )

    [(statement, parameters)] = client.read_calls
    flat = _flat(statement)
    over_nodes = flat.index("all(node IN nodes(path)")
    over_relations = flat.index("all(relation IN relationships(path)")
    assert _flat(access_predicate("node")) in flat[over_nodes:over_relations]
    assert _flat(access_predicate("relation")) in flat[over_relations : flat.index("RETURN")]
    assert parameters["authorized_document_ids"] == ["document-readable"]
    assert parameters["authorized_source_scope_ids"] == ["scope-readable"]
    assert "access_unrestricted" not in parameters
    assert parameters["tenant_visible"] is True
    assert "document-readable" not in statement
