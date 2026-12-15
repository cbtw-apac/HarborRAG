"""Every knowledge-graph node and relation row carries the labels rule GL gives it."""

from __future__ import annotations

from typing import cast

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
    knowledge_provisioning,
)
from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_adapters.repositories.graph.falkordb.knowledge_mapping import KnowledgeGraphMapper
from harborrag_adapters.repositories.graph.falkordb.knowledge_writes import _node_row
from harborrag_core.chunking import RelationType
from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS, LABEL_TENANT_KEY, SourceLabels
from harborrag_core.storage import StorageOperationContext

from .fakes import FakeFalkorDBClient, FakeQueryResult, HeaderItem

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
OWN_SCOPE = "scope-own"
OTHER_SCOPE = "scope-other"
CONTEXT = StorageOperationContext.system(TENANT)
LABELS = SourceLabels(TENANT, "prj_graph", "src_graph")
WRITE_LABELS = GraphWriteLabels(LABELS, OWN_SCOPE)
VERSION = "version-1"


def _repository(client: FakeFalkorDBClient) -> FalkorKnowledgeGraphRepository:
    """Return a knowledge-graph repository over the fake client."""
    return FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(), client=cast(FalkorDBClient, client)
    )


def _tenant_node() -> GraphNodeRecord:
    """Return the tenant node every projection writes."""
    return GraphNodeRecord(
        node_key="node-tenant",
        node_kind=KnowledgeNodeKind.TENANT,
        entity_type=GraphEntityType.TENANT,
        logical_id=TENANT,
        ownership_scope=GraphOwnershipScope.TENANT,
        owner_id=TENANT,
        title=TENANT,
    )


def _version_node() -> GraphNodeRecord:
    """Return the writer's own document version node."""
    return GraphNodeRecord(
        node_key="node-version",
        node_kind=KnowledgeNodeKind.DOCUMENT_VERSION,
        entity_type=GraphEntityType.DOCUMENT_VERSION,
        logical_id="document-1",
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id=TENANT,
        source_scope_id=OWN_SCOPE,
        document_id="document-1",
        document_version_id=VERSION,
        title="Guide",
    )


def _source_entity(*, scope: str, placeholder: bool) -> GraphNodeRecord:
    """Return a Jira issue node of ``scope``, as a placeholder or as the concrete item."""
    return GraphNodeRecord(
        node_key=f"node-issue-{scope}",
        node_kind=KnowledgeNodeKind.SOURCE_ENTITY,
        entity_type=GraphEntityType.JIRA_ISSUE,
        logical_id="OPS-4",
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id=TENANT,
        source_scope_id=scope,
        title="OPS-4",
        attributes={"placeholder": True} if placeholder else {},
    )


def _link(target: GraphNodeRecord, *, scope: str = OWN_SCOPE) -> GraphEdgeRecord:
    """Return a native link support from the own version node to ``target``."""
    return GraphEdgeRecord(
        relation_id=f"relation-{target.node_key}-{scope}",
        relation_type=RelationType.LINKS_TO,
        source_node_key=_version_node().node_key,
        target_node_key=target.node_key,
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id=TENANT,
        source_scope_id=scope,
        document_id="document-1",
        document_version_id=VERSION,
        attributes={"source_relation": True},
        source_relation_version="graph-v1",
        source_explicit=True,
    )


def _written_rows(client: FakeFalkorDBClient) -> dict[str, dict[str, object]]:
    """Return every written node and relation row by its node key or relation ID."""
    rows = [row for _, parameters in client.write_calls for row in parameters.get("rows", ())]
    return {str(row.get("relation_id") or row["node_key"]): row for row in rows}


def _labels_of(row: dict[str, object]) -> dict[str, object]:
    """Return the label properties a row holds."""
    return {key: row[key] for key in LABEL_PAYLOAD_KEYS if key in row}


def _verified(client: FakeFalkorDBClient, nodes: tuple[GraphNodeRecord, ...]) -> None:
    """Queue the read-back of a replacement whose nodes and one link all verify."""
    client.read_results = [
        FakeQueryResult(
            [HeaderItem("node_key"), HeaderItem("occurrences")],
            [[node.node_key, 1] for node in nodes],
        ),
        FakeQueryResult(
            [
                HeaderItem("relation_id"),
                HeaderItem("source_node_key"),
                HeaderItem("target_node_key"),
                HeaderItem("occurrences"),
            ],
            [[_link(nodes[1]).relation_id, nodes[0].node_key, nodes[1].node_key, 1]],
        ),
        FakeQueryResult([HeaderItem("relationship_type"), HeaderItem("relations")], []),
    ]


@pytest.mark.asyncio
async def test_node_and_relation_rows_carry_their_scope_labels() -> None:
    """Own-scope rows hold all three labels and the tenant node the tenant label only.

    Kills the mutant that writes node or relation rows without labels.
    """
    client = FakeFalkorDBClient()
    own_issue = _source_entity(scope=OWN_SCOPE, placeholder=False)
    nodes = (_tenant_node(), _version_node(), own_issue)

    await _repository(client).write_projection(
        nodes, (_link(own_issue),), labels=WRITE_LABELS, context=CONTEXT
    )

    rows = _written_rows(client)
    assert _labels_of(rows["node-tenant"]) == {LABEL_TENANT_KEY: TENANT}
    for key in ("node-version", own_issue.node_key, _link(own_issue).relation_id):
        assert _labels_of(rows[key]) == LABELS.payload(), key


@pytest.mark.asyncio
async def test_other_scope_placeholder_row_carries_the_tenant_label_only() -> None:
    """A stand-in for another scope's item holds the tenant label and nothing more.

    Kills the mutant that labels every row with the writer's labels, which would claim
    another source's item for this one.
    """
    client = FakeFalkorDBClient()
    placeholder = _source_entity(scope=OTHER_SCOPE, placeholder=True)

    await _repository(client).write_projection(
        (_version_node(), placeholder), (_link(placeholder),), labels=WRITE_LABELS, context=CONTEXT
    )

    rows = _written_rows(client)
    assert _labels_of(rows[placeholder.node_key]) == {LABEL_TENANT_KEY: TENANT}
    assert _labels_of(rows[_link(placeholder).relation_id]) == LABELS.payload()


@pytest.mark.asyncio
@pytest.mark.parametrize("record", ["node", "relation"])
async def test_other_scope_non_placeholder_is_refused_before_any_write(record: str) -> None:
    """A concrete record of another scope fails the write before any statement runs.

    Kills the mutant that builds and writes node rows before checking the relations, which
    would leave the nodes written when a relation is refused.
    """
    client = FakeFalkorDBClient()
    placeholder = _source_entity(scope=OTHER_SCOPE, placeholder=True)
    nodes = (_version_node(), placeholder)
    relations = (_link(placeholder),)
    if record == "node":
        nodes = (_version_node(), _source_entity(scope=OTHER_SCOPE, placeholder=False))
    else:
        relations = (_link(placeholder, scope=OTHER_SCOPE),)

    with pytest.raises(SourceLabelsInvalidError) as refused:
        await _repository(client).write_projection(
            nodes, relations, labels=WRITE_LABELS, context=CONTEXT
        )

    assert refused.value.gap is LabelGap.GRAPH_UNLABELLED
    assert client.write_calls == []


@pytest.mark.asyncio
async def test_labels_of_another_tenant_are_refused_before_any_write() -> None:
    """Labels whose tenant differs from the storage context write nothing.

    Kills the mutant that stamps whatever labels it is given, which would put another
    tenant's label on this tenant's records.
    """
    client = FakeFalkorDBClient()
    foreign = GraphWriteLabels(SourceLabels("tenant-2", "prj_graph", "src_graph"), OWN_SCOPE)

    with pytest.raises(SourceLabelsInvalidError) as refused:
        await _repository(client).write_projection(
            (_version_node(),), (), labels=foreign, context=CONTEXT
        )

    assert refused.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert client.write_calls == []


@pytest.mark.asyncio
async def test_relation_repair_rows_carry_labels() -> None:
    """Relation repair writes its nodes and links with the same labels as the release.

    Kills the mutant where ``knowledge_repair`` upserts without labels: ``SET node = row``
    would then erase the labels the release stamped.
    """
    client = FakeFalkorDBClient()
    own_issue = _source_entity(scope=OWN_SCOPE, placeholder=False)
    nodes = (_version_node(), own_issue)
    _verified(client, nodes)

    await _repository(client).replace_source_relations(
        VERSION, nodes, (_link(own_issue),), labels=WRITE_LABELS, context=CONTEXT
    )

    rows = _written_rows(client)
    for key in ("node-version", own_issue.node_key, _link(own_issue).relation_id):
        assert _labels_of(rows[key]) == LABELS.payload(), key


def test_knowledge_reads_ignore_label_properties() -> None:
    """A stored node holding the three labels maps back to a record without them.

    Kills the mutant that leaves the keys out of ``_INTERNAL_PROPERTY_KEYS``: the strict
    record model would then reject every labelled node on read.
    """
    node = _version_node()
    raw = {**_node_row(node, labels=WRITE_LABELS, tenant_id=TENANT), **LABELS.payload()}

    mapped = KnowledgeGraphMapper.node(raw)

    assert mapped.node_key == node.node_key
    assert not set(LABEL_PAYLOAD_KEYS) & set(mapped.model_dump())


@pytest.mark.asyncio
async def test_label_properties_are_indexed() -> None:
    """Provisioning creates a node index for each label key.

    Kills the mutant that leaves the label keys out of ``_INDEXED_PROPERTIES``, which would
    make every label filter scan the tenant's graph.
    """
    client = FakeFalkorDBClient()

    await knowledge_provisioning.provision_graph(cast(FalkorDBClient, client))

    statements = {statement for statement, _ in client.write_calls}
    for key in LABEL_PAYLOAD_KEYS:
        assert f"CREATE INDEX FOR (node:KnowledgeNode) ON (node.{key})" in statements
