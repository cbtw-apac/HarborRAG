"""Every graph read refuses a missing scope before any query.

The core fake, both engine fakes and the FalkorDB repository run through the same inputs,
so a double that drifts from the adapter fails here. Each implementation runs every read it
defines. FalkorDB runs on a client factory that records each graph it is asked for and
opens none.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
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
from harborrag_core.testing.graph_fakes import FakeKnowledgeGraphRepository
from harborrag_engine.testing.retrieval_fakes import FailingGraphRepository, FakeGraphRepository

pytestmark = [pytest.mark.unit, pytest.mark.acl]

GRAPH_CONTRACT_IMPLEMENTATIONS: tuple[str, ...] = (
    "harborrag_adapters.repositories.graph.falkordb.knowledge:FalkorKnowledgeGraphRepository",
    "harborrag_core.testing.graph_fakes:FakeKnowledgeGraphRepository",
    "harborrag_engine.testing.retrieval_fakes:FailingGraphRepository",
    "harborrag_engine.testing.retrieval_fakes:FakeGraphRepository",
)
"""The ``module:Qualname`` of every graph read implementation this suite runs.

The root coverage gate reads this tuple, so a new graph reader must be listed here or
named there as a delegate.
"""

CONTEXT = StorageOperationContext.system("tenant-acl")
LISTED = GraphAccessScope(document_ids=("document-readable",), source_scope_ids=("scope-readable",))
NOT_A_SCOPE: Any = {"document_ids": ("document-readable",)}
"""A value with a scope's field that is no ``GraphAccessScope``."""
FALKORDB = GRAPH_CONTRACT_IMPLEMENTATIONS[0]


class _ClientOpenedError(Exception):
    """A FalkorDB read asked for its tenant's graph client."""


class _RecordingFactory:
    """Tenant graph client factory that records each graph asked for and opens none.

    A read that reaches its client stops with ``_ClientOpenedError`` before any query.

    Attributes:
        graphs: Name of each graph a client was asked for, in order.
    """

    graphs: list[str]

    def __init__(self) -> None:
        self.graphs = []

    def create(self, graph_name: str, *, readonly: bool) -> NoReturn:
        """Record ``graph_name``, then stop the read before any query."""
        del readonly
        self.graphs.append(graph_name)
        raise _ClientOpenedError(graph_name)


def _falkordb(factory: _RecordingFactory) -> FalkorKnowledgeGraphRepository:
    """Return a tenant-isolated FalkorDB repository whose clients come from ``factory``."""
    return FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(tenant_isolation=True), client_factory=factory
    )


def qualified_name(graph_type: type) -> str:
    """Return ``module:Qualname`` of a class, the key the coverage gate scans for."""
    return f"{graph_type.__module__}:{graph_type.__qualname__}"


def _builders_by_class() -> dict[str, Callable[[_RecordingFactory], object]]:
    """Return each graph's builder, keyed by the qualified name of what it builds."""
    builders: tuple[Callable[[_RecordingFactory], object], ...] = (
        lambda _factory: FailingGraphRepository(),
        lambda _factory: FakeGraphRepository(),
        lambda _factory: FakeKnowledgeGraphRepository(),
        _falkordb,
    )
    return {qualified_name(type(build(_RecordingFactory()))): build for build in builders}


GRAPHS = _builders_by_class()
"""Every graph a read can run on in tests or production, by qualified class name."""

type _Read = Callable[[Any, GraphAccessScope | None], Awaitable[object]]
"""One graph read, called on a graph with the scope under test."""

READS: dict[str, _Read] = {
    "traverse": lambda graph, scope: graph.traverse(
        "node-a",
        max_depth=1,
        max_nodes=10,
        direction="both",
        access_scope=scope,
        context=CONTEXT,
    ),
    "search_triplets": lambda graph, scope: graph.search_triplets(
        GraphTripletQuery(predicate=RelationType.CONTAINS, access_scope=scope), context=CONTEXT
    ),
    "find_paths": lambda graph, scope: graph.find_paths(
        GraphPathQuery(start_node="node-a", end_node="node-b", access_scope=scope),
        context=CONTEXT,
    ),
    "expand_subgraph": lambda graph, scope: graph.expand_subgraph(
        GraphSubgraphQuery(start_node="node-a", access_scope=scope), context=CONTEXT
    ),
    "resolve_nodes": lambda graph, scope: graph.resolve_nodes(
        GraphNodeResolutionQuery(
            selector_kind=GraphNodeSelectorKind.NODE_KEY, value="node-a", access_scope=scope
        ),
        context=CONTEXT,
    ),
}
"""Every graph read, keyed by its method name."""


def _cases() -> list[Any]:
    """Return one case per listed implementation and each read its class defines."""
    return [
        pytest.param(graph, read, id=f"{graph.rpartition(':')[2]}-{read}")
        for graph in GRAPH_CONTRACT_IMPLEMENTATIONS
        for read in sorted(READS)
        if callable(getattr(type(GRAPHS[graph](_RecordingFactory())), read, None))
    ]


CASES = _cases()


def test_the_suite_builds_every_listed_implementation_and_no_other() -> None:
    """The listed qualified names are exactly the graphs the cases are built from.

    Mutants killed: a graph added to the builders but not listed, which the coverage gate
    would never ask about; a listed name that no builder makes.
    """
    assert sorted(GRAPHS) == sorted(GRAPH_CONTRACT_IMPLEMENTATIONS)


@pytest.mark.parametrize(("graph", "read"), CASES)
@pytest.mark.asyncio
async def test_graph_read_without_scope_is_refused_before_any_query(graph: str, read: str) -> None:
    """A read with no scope is refused, and FalkorDB asks for no tenant client.

    Mutants killed: ``access_parameters(None)`` or ``require_graph_access(None)`` read as
    an unrestricted scope again; a FalkorDB refusal placed after ``database_for``; a fake
    that accepts any scope.
    """
    factory = _RecordingFactory()

    with pytest.raises(HarborAccessFilterRequiredError) as raised:
        await READS[read](GRAPHS[graph](factory), None)

    assert str(raised.value) == GRAPH_ACCESS_REQUIRED_MESSAGE
    assert factory.graphs == []


@pytest.mark.parametrize(
    "graph", GRAPH_CONTRACT_IMPLEMENTATIONS, ids=lambda graph: graph.rpartition(":")[2]
)
@pytest.mark.asyncio
async def test_traverse_with_a_value_that_is_no_scope_is_refused(graph: str) -> None:
    """A value that only looks like a scope is refused like a missing one, before any client.

    Only ``traverse`` takes its scope as an argument. The other reads take it in a query
    model, which validates the field.

    Mutants killed: ``require_graph_access`` passing any value but ``None``; a fake that
    checks only for ``None``.
    """
    factory = _RecordingFactory()

    with pytest.raises(HarborAccessFilterRequiredError) as raised:
        await READS["traverse"](GRAPHS[graph](factory), NOT_A_SCOPE)

    assert str(raised.value) == GRAPH_ACCESS_REQUIRED_MESSAGE
    assert factory.graphs == []


@pytest.mark.parametrize("read", sorted(READS))
@pytest.mark.asyncio
async def test_a_listed_scope_reaches_the_falkordb_client(read: str) -> None:
    """A read under a listed scope asks for its tenant's client, so an empty record means something.

    Mutant killed: a factory the repository never asks, which would pass every refusal.
    """
    factory = _RecordingFactory()

    with pytest.raises(_ClientOpenedError):
        await READS[read](GRAPHS[FALKORDB](factory), LISTED)

    assert len(factory.graphs) == 1
