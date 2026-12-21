"""The FalkorDB graph builds its access parameters and predicate from the caller's scope.

The refusal of every read without a scope runs in the graph port contract, with the
fakes, in ``packages/harborrag-runtime/tests/acl/test_graph_port_access_contract.py``.
"""

from __future__ import annotations

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_adapters.repositories.graph.falkordb.knowledge_support import (
    access_parameters,
    access_predicate,
)
from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.ports.indexing import GRAPH_ACCESS_REQUIRED_MESSAGE
from harborrag_core.retrieval import GraphAccessScope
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
