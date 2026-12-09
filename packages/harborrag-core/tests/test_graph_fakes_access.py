"""The core graph fake refuses a traversal without the caller's access scope."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.ports.indexing import GRAPH_ACCESS_REQUIRED_MESSAGE
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.testing.graph_fakes import FakeKnowledgeGraphRepository

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.mark.parametrize(
    "scope",
    [None, GraphAccessScope(tenant_shared=True)],
    ids=["none", "tenant_shared"],
)
@pytest.mark.asyncio
async def test_fake_graph_traverse_refuses_missing_scope(scope: GraphAccessScope | None) -> None:
    """Kills a core fake that walks without a scope, so core tests pass where FalkorDB refuses."""
    graph = FakeKnowledgeGraphRepository()

    with pytest.raises(HarborAccessFilterRequiredError) as raised:
        await graph.traverse(
            "node-1",
            max_depth=1,
            max_nodes=10,
            direction="both",
            access_scope=scope,
            context=StorageOperationContext.system("tenant-acl"),
        )

    assert str(raised.value) == GRAPH_ACCESS_REQUIRED_MESSAGE
