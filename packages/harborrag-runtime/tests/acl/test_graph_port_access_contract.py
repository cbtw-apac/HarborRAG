"""Every graph traversal refuses a missing or tenant-shared scope with the same error.

The case runs the core fake, both engine fakes and the FalkorDB repository through the
same inputs, so a double that drifts from the adapter fails here. FalkorDB runs on a
client factory that fails if any tenant client is asked for.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.ports.indexing import GRAPH_ACCESS_REQUIRED_MESSAGE
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.graph_fakes import FakeKnowledgeGraphRepository
from harborrag_engine.retrieval.service.contracts import KnowledgeGraphReader
from harborrag_engine.testing.retrieval_fakes import FailingGraphRepository, FakeGraphRepository

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CONTEXT = StorageOperationContext.system("tenant-acl")


class _NoClientFactory:
    """Graph client factory that fails the test when a tenant client is asked for."""

    def create(self, graph_name: str, *, readonly: bool) -> object:
        """Fail: a refused traversal must not open a graph client."""
        del graph_name, readonly
        raise AssertionError("a refused traversal opened a graph client")


def _falkordb() -> FalkorKnowledgeGraphRepository:
    """Return a tenant-isolated FalkorDB repository that can open no client."""
    return FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(tenant_isolation=True),
        client_factory=_NoClientFactory(),  # type: ignore[arg-type]
    )


GRAPHS: dict[str, Callable[[], KnowledgeGraphReader]] = {
    "core_fake": FakeKnowledgeGraphRepository,
    "engine_fake": FakeGraphRepository,
    "engine_failing_fake": FailingGraphRepository,
    "falkordb": _falkordb,
}
"""Every graph a traversal can run on in tests or production, by name."""


@pytest.mark.parametrize(
    "scope",
    [None, GraphAccessScope(tenant_shared=True)],
    ids=["none", "tenant_shared"],
)
@pytest.mark.parametrize("graph", sorted(GRAPHS))
@pytest.mark.asyncio
async def test_every_graph_refuses_a_missing_or_tenant_shared_scope(
    graph: str, scope: GraphAccessScope | None
) -> None:
    """Kills a graph double that accepts any scope, so tests pass where FalkorDB refuses."""
    with pytest.raises(HarborAccessFilterRequiredError) as raised:
        await GRAPHS[graph]().traverse(
            "node-1",
            max_depth=1,
            max_nodes=10,
            direction="both",
            access_scope=scope,  # type: ignore[arg-type]
            context=CONTEXT,
        )

    assert str(raised.value) == GRAPH_ACCESS_REQUIRED_MESSAGE
