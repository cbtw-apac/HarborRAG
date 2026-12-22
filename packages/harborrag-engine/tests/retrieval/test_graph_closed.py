"""Graph surfaces and the document listing refuse before any store is touched."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

import pytest

from harborrag_core.contracts.errors import ClosedUnderAclError, GraphSearchClosedError
from harborrag_core.contracts.reader import (
    DocumentListRequest,
    EntityFindRequest,
    GraphNodeResolveRequest,
)
from harborrag_core.retrieval import (
    GraphNodeResolutionQuery,
    GraphNodeSelectorKind,
    GraphPathQuery,
    GraphSubgraphQuery,
    GraphTripletQuery,
)
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import (
    FakeEmbedClient,
    RecordingStore,
    policy,
    reader_access,
    resources,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

NODE = "node-alpha"


@dataclass(frozen=True)
class ClosedWorld:
    """A retrieval service whose every store records its calls.

    Attributes:
        service: The service under test.
        embed: Embedding client, which records each query it embeds.
        graph: Knowledge graph.
        topology: Topology store, which ``graph_access_scope`` reads before the graph.
        summaries: Summary views.
        entities: Entity-summary search.
        sources: Source catalog.
        snapshots: Document snapshots.
    """

    service: RuntimeRetrievalService
    embed: FakeEmbedClient
    graph: RecordingStore
    topology: RecordingStore
    summaries: RecordingStore
    entities: RecordingStore
    sources: RecordingStore
    snapshots: RecordingStore


def _world() -> ClosedWorld:
    """Build a service with every graph, listing and entity store configured and recording."""
    embed = FakeEmbedClient()
    graph, topology, summaries, entities, sources, snapshots = (RecordingStore() for _ in range(6))
    service = RuntimeRetrievalService(
        resources=replace(
            resources(embed=embed, graph=graph),
            topology_repository=topology,  # type: ignore[arg-type]  # records any port method
            summary_repository=summaries,  # type: ignore[arg-type]  # records any port method
            entity_summary_search=entities,  # type: ignore[arg-type]  # records any port method
            source_catalog=sources,  # type: ignore[arg-type]  # records any port method
            document_snapshots=snapshots,  # type: ignore[arg-type]  # records any port method
        ),
        policy=policy(),
    )
    return ClosedWorld(service, embed, graph, topology, summaries, entities, sources, snapshots)


def _triplets(service: RuntimeRetrievalService) -> Awaitable[object]:
    return service.search_graph_triplets(GraphTripletQuery(subject=NODE), access=reader_access())


def _paths(service: RuntimeRetrievalService) -> Awaitable[object]:
    return service.search_graph_paths(
        GraphPathQuery(start_node=NODE, end_node="node-beta"), access=reader_access()
    )


def _subgraph(service: RuntimeRetrievalService) -> Awaitable[object]:
    return service.search_graph_subgraph(
        GraphSubgraphQuery(start_node=NODE), access=reader_access()
    )


def _find_entities(service: RuntimeRetrievalService) -> Awaitable[object]:
    return service.find_entities(
        EntityFindRequest(access=reader_access(), query="who reviews round 2")
    )


def _resolve_graph_nodes(service: RuntimeRetrievalService) -> Awaitable[object]:
    return service.resolve_graph_nodes(
        GraphNodeResolveRequest(
            access=reader_access(),
            query=GraphNodeResolutionQuery(
                selector_kind=GraphNodeSelectorKind.NODE_KEY, value=NODE
            ),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "surface",
    [
        pytest.param(_triplets, id="triplets"),
        pytest.param(_paths, id="paths"),
        pytest.param(_subgraph, id="subgraph"),
        pytest.param(_find_entities, id="find_entities"),
        pytest.param(_resolve_graph_nodes, id="resolve_graph_nodes"),
    ],
)
async def test_graph_surfaces_refused_before_the_store(
    surface: Callable[[RuntimeRetrievalService], Awaitable[object]],
) -> None:
    """A whole-tenant reader's graph search is refused before any store or model call.

    The topology double also stands for ``allowed_document_ids``, which
    ``graph_access_scope`` reads before the graph store.

    Mutants killed: the refusal placed after ``graph_access_scope``, after the query
    embedding, or after the store call.
    """
    world = _world()

    with pytest.raises(GraphSearchClosedError, match="graph search is closed"):
        await surface(world.service)

    assert world.graph.calls == []
    assert world.topology.calls == []
    assert world.summaries.calls == []
    assert world.entities.calls == []
    assert world.embed.requests == []


@pytest.mark.asyncio
async def test_document_listing_closed_before_any_store() -> None:
    """Listing documents is refused for a whole-tenant reader before any read.

    Mutant killed: the ``ClosedUnderAclError`` raised after the source catalog or
    topology call.
    """
    world = _world()

    with pytest.raises(ClosedUnderAclError):
        await world.service.list_documents(DocumentListRequest(access=reader_access(), limit=5))

    assert world.sources.calls == []
    assert world.topology.calls == []
    assert world.snapshots.calls == []


@pytest.mark.asyncio
async def test_recording_store_records_an_awaited_call() -> None:
    """Awaiting a method of the recording double records the method's name.

    Mutant killed: the recording double records nothing, which would let every zero-call
    assertion in this module pass whatever the code under test reads.
    """
    store = RecordingStore()

    await store.allowed_document_ids("tenant-1", access=reader_access())

    assert store.calls == ["allowed_document_ids"]
