"""Contract tests for FakeKnowledgeGraphRepository, the core-owned graph port fake.

The port is the contract, so the first exercise of a change to it belongs here rather
than in an adapter suite. `delete_relations` gets the most attention: what it must *not*
do is the load-bearing half.
"""

from __future__ import annotations

import pytest

from harborrag_core.chunking import RelationType
from harborrag_core.contracts.errors import SourceLabelsInvalidError
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import LABEL_TENANT_KEY, SourceLabels
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.testing.graph_fakes import FakeKnowledgeGraphRepository

pytestmark = [pytest.mark.unit, pytest.mark.whitebox]

_CONTEXT = StorageOperationContext.system("tenant-1")
_SCOPE_1 = SourceLabels("tenant-1", "prj_docs", "src_scope_1")
_LABELS = GraphWriteLabels(_SCOPE_1, "scope-1")
_SCOPE_2_LABELS = GraphWriteLabels(SourceLabels("tenant-1", "prj_docs", "src_scope_2"), "scope-2")


def _source_entity(node_key: str, logical_id: str) -> GraphNodeRecord:
    return GraphNodeRecord(
        node_key=node_key,
        node_kind=KnowledgeNodeKind.SOURCE_ENTITY,
        entity_type=GraphEntityType.LOCAL_FILE,
        logical_id=logical_id,
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id="tenant-1",
        source_scope_id="scope-1",
    )


def _link(
    relation_id: str,
    source_node_key: str,
    target_node_key: str,
    *,
    relation_type: RelationType = RelationType.LINKS_TO,
) -> GraphEdgeRecord:
    return GraphEdgeRecord(
        relation_id=relation_id,
        relation_type=relation_type,
        source_node_key=source_node_key,
        target_node_key=target_node_key,
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id="tenant-1",
        source_scope_id="scope-1",
        source_relation_version="2.0",
        source_explicit=True,
    )


async def _seeded() -> FakeKnowledgeGraphRepository:
    """One linker with two links -- one to a real item, one to a placeholder stub.

    The linker is also a member of its container, so it stays attached when its links go.
    """
    graph = FakeKnowledgeGraphRepository()
    await graph.write_projection(
        (
            _source_entity("container", "docs"),
            _source_entity("linker", "docs/a.txt"),
            _source_entity("stub", "docs/b.txt"),
            _source_entity("other", "docs/c.txt"),
        ),
        (
            _link("holds", "container", "linker", relation_type=RelationType.CONTAINS),
            _link("to-stub", "linker", "stub"),
            _link("to-other", "linker", "other"),
        ),
        labels=_LABELS,
        context=_CONTEXT,
    )
    return graph


@pytest.mark.asyncio
async def test_delete_relations_retracts_by_id_and_leaves_every_node() -> None:
    """The whole contract: relations go, nodes stay -- including the now-edgeless one.

    Deleting the far end would mean deciding it from a degree read in one call and
    deleting it in another, while a concurrent projection may have staged that same
    placeholder without its relation yet. An implementation that "tidies up" here is the
    one this test exists to reject. The node left behind reaches nothing, which is why
    leaving it is safe.
    """
    graph = await _seeded()

    await graph.delete_relations((_link("to-stub", "linker", "stub"),), context=_CONTEXT)

    assert set(graph.relations) == {"holds", "to-other"}
    assert set(graph.nodes) == {"container", "linker", "stub", "other"}
    assert [relation.relation_id for relation in graph.retracted_relations] == ["to-stub"]
    traversal = await graph.traverse(
        "stub",
        max_depth=2,
        max_nodes=10,
        direction="both",
        access_scope=GraphAccessScope(source_scope_ids=("scope-1",)),
        context=_CONTEXT,
    )
    assert traversal.nodes == () and traversal.relations == ()


@pytest.mark.asyncio
async def test_delete_relations_is_idempotent_and_empty_input_is_a_no_op() -> None:
    """Repair calls this on every document it repairs, most of which supersede nothing."""
    graph = await _seeded()

    await graph.delete_relations((), context=_CONTEXT)
    assert set(graph.relations) == {"holds", "to-stub", "to-other"}
    assert graph.retracted_relations == []

    retraction = (_link("to-stub", "linker", "stub"),)
    await graph.delete_relations(retraction, context=_CONTEXT)
    await graph.delete_relations(retraction, context=_CONTEXT)
    assert set(graph.relations) == {"holds", "to-other"}


@pytest.mark.asyncio
async def test_delete_relations_rejects_another_tenants_relation() -> None:
    """Mirrors the FalkorDB repository: the owner is checked, not assumed."""
    graph = await _seeded()

    with pytest.raises(ValueError, match="owner does not match"):
        await graph.delete_relations(
            (_link("to-stub", "linker", "stub"),),
            context=StorageOperationContext.system("tenant-2"),
        )

    assert set(graph.relations) == {"holds", "to-stub", "to-other"}
    assert graph.retracted_relations == []


@pytest.mark.asyncio
async def test_online_item_cleanup_leaves_unrelated_edgeless_staged_nodes() -> None:
    """Another document can stage an identity while this item is retired.

    Only the requested item and the links touching it go. Staged orphans stay.
    """
    graph = await _seeded()
    await graph.delete_relations((_link("to-stub", "linker", "stub"),), context=_CONTEXT)

    await graph.delete_source_item("other", context=_CONTEXT)

    assert set(graph.nodes) == {"container", "linker", "stub"}
    assert set(graph.relations) == {"holds"}
    assert await graph.tenant_projection_counts(context=_CONTEXT) == (3, 1)


@pytest.mark.asyncio
async def test_removing_a_scope_leaves_a_shared_external_stub_for_pruning() -> None:
    """Parity with FalkorDB: the stub's scope is only its last declarer's.

    Removing scope 2 takes its own node and link, and the stub stays while scope 1
    links to it. Once orphaned, the stub is left for pruning, not deleted by scope.
    """
    graph = FakeKnowledgeGraphRepository()
    stub = _source_entity("stub", "EXT-1").model_copy(
        update={"source_scope_id": "scope-2", "attributes": {"placeholder": True, "external": True}}
    )
    in_scope_2 = _source_entity("linker-2", "docs/b.txt").model_copy(
        update={"source_scope_id": "scope-2"}
    )
    await graph.write_projection(
        (_source_entity("linker-1", "docs/a.txt"), stub),
        (_link("from-1", "linker-1", "stub"),),
        labels=_LABELS,
        context=_CONTEXT,
    )
    await graph.write_projection(
        (in_scope_2,),
        (_link("from-2", "linker-2", "stub").model_copy(update={"source_scope_id": "scope-2"}),),
        labels=_SCOPE_2_LABELS,
        context=_CONTEXT,
    )

    await graph.delete_source_scope("scope-2", context=_CONTEXT)

    assert set(graph.nodes) == {"linker-1", "stub"}
    assert set(graph.relations) == {"from-1"}

    await graph.delete_source_scope("scope-1", context=_CONTEXT)

    assert set(graph.nodes) == {"stub"}
    assert await graph.prune_external_stubs(context=_CONTEXT) == 1
    assert graph.nodes == {}


@pytest.mark.acl
@pytest.mark.asyncio
async def test_write_projection_labels_every_record_or_writes_nothing() -> None:
    """Own-scope records get three labels, placeholders the tenant label, others refusal.

    Kills the mutant where the fake stores records before labelling all of them, so a
    refused relation leaves its nodes written, unlike the FalkorDB repository.
    """
    graph = FakeKnowledgeGraphRepository()
    placeholder = _source_entity("stub", "EXT-1").model_copy(
        update={"source_scope_id": "scope-2", "attributes": {"placeholder": True}}
    )
    await graph.write_projection(
        (_source_entity("linker", "docs/a.txt"), placeholder),
        (_link("to-stub", "linker", "stub"),),
        labels=_LABELS,
        context=_CONTEXT,
    )
    foreign_link = _link("foreign", "linker", "stub").model_copy(
        update={"source_scope_id": "scope-2"}
    )

    with pytest.raises(SourceLabelsInvalidError):
        await graph.write_projection(
            (_source_entity("late", "docs/z.txt"),),
            (foreign_link,),
            labels=_LABELS,
            context=_CONTEXT,
        )

    assert graph.labels_by_key == {
        "linker": _SCOPE_1.payload(),
        "stub": {LABEL_TENANT_KEY: "tenant-1"},
        "to-stub": _SCOPE_1.payload(),
    }
    assert set(graph.nodes) == {"linker", "stub"}


@pytest.mark.acl
@pytest.mark.asyncio
async def test_write_projection_refuses_labels_of_another_tenant() -> None:
    """Labels of another tenant than the storage context's write nothing.

    Kills the mutant where the tenant check is dropped, so one tenant's records carry
    another tenant's labels, which the FalkorDB repository refuses.
    """
    graph = FakeKnowledgeGraphRepository()
    other_tenant = GraphWriteLabels(SourceLabels("tenant-2", "prj_docs", "src_scope_1"), "scope-1")

    with pytest.raises(SourceLabelsInvalidError):
        await graph.write_projection(
            (_source_entity("linker", "docs/a.txt"),), (), labels=other_tenant, context=_CONTEXT
        )

    assert graph.nodes == {} and graph.labels_by_key == {}


@pytest.mark.acl
@pytest.mark.asyncio
async def test_placeholder_written_over_a_concrete_node_keeps_the_nodes_labels() -> None:
    """Another scope's placeholder for a stored node leaves that node and its labels alone.

    Kills the mutant where the fake stores a placeholder over a concrete node, which
    cuts the node's labels down to the tenant label, while the FalkorDB repository's
    ``ON MATCH`` guard keeps the node as it is.
    """
    graph = FakeKnowledgeGraphRepository()
    real = _source_entity("shared", "docs/b.txt")
    await graph.write_projection((real,), (), labels=_LABELS, context=_CONTEXT)
    placeholder = real.model_copy(update={"attributes": {"placeholder": True}})

    await graph.write_projection((placeholder,), (), labels=_SCOPE_2_LABELS, context=_CONTEXT)

    assert graph.labels_by_key == {"shared": _SCOPE_1.payload()}
    assert graph.nodes == {"shared": real}
