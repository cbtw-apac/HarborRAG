"""A real FalkorDB keeps the labels after the release write and after relation repair."""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_adapters.repositories.graph.falkordb.knowledge_support import read_rows
from harborrag_core.chunking import RelationType
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.storage import StorageOperationContext

pytestmark = [pytest.mark.integration, pytest.mark.acl]

TENANT = "CANARY-TENANT-A"
SCOPE = "scope-live"
VERSION = "version-live"
LABELS = SourceLabels(TENANT, "prj_live", "src_live")


def _config(url: str) -> FalkorDBGraphConfig:
    """Return a config for a fresh graph on the FalkorDB at ``url``."""
    parts = urlsplit(url)
    return FalkorDBGraphConfig(
        host=parts.hostname or "localhost",
        port=parts.port or 6379,
        graph_name=f"acl_labels_{secrets.token_hex(6)}",
    )


def _version_node() -> GraphNodeRecord:
    """Return the document version node of the written document."""
    return GraphNodeRecord(
        node_key="live-node-version",
        node_kind=KnowledgeNodeKind.DOCUMENT_VERSION,
        entity_type=GraphEntityType.DOCUMENT_VERSION,
        logical_id="document-live",
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id=TENANT,
        source_scope_id=SCOPE,
        document_id="document-live",
        document_version_id=VERSION,
        title="Guide",
    )


def _issue_node() -> GraphNodeRecord:
    """Return the Jira issue node the document version links to, in the same scope."""
    return GraphNodeRecord(
        node_key="live-node-issue",
        node_kind=KnowledgeNodeKind.SOURCE_ENTITY,
        entity_type=GraphEntityType.JIRA_ISSUE,
        logical_id="OPS-4",
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id=TENANT,
        source_scope_id=SCOPE,
        title="OPS-4",
    )


def _link() -> GraphEdgeRecord:
    """Return the native link support from the document version to the issue."""
    return GraphEdgeRecord(
        relation_id="live-relation-link",
        relation_type=RelationType.LINKS_TO,
        source_node_key=_version_node().node_key,
        target_node_key=_issue_node().node_key,
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id=TENANT,
        source_scope_id=SCOPE,
        document_id="document-live",
        document_version_id=VERSION,
        attributes={"source_relation": True},
        source_relation_version="graph-v1",
        source_explicit=True,
    )


@pytest.mark.asyncio
async def test_live_write_then_repair_keeps_labels(acl_falkordb_url: str) -> None:
    """Every own-scope node holds the three labels after the write and after repair.

    Kills the mutant where relation repair upserts without labels: ``SET node = row``
    would then erase the labels the release stamped, which only a real store shows.
    """
    repository = FalkorKnowledgeGraphRepository(_config(acl_falkordb_url))
    context = StorageOperationContext.system(TENANT)
    labels = GraphWriteLabels(LABELS, SCOPE)
    nodes = (_version_node(), _issue_node())
    await repository.connect()
    try:
        await repository.write_projection(nodes, (_link(),), labels=labels, context=context)
        await repository.replace_source_relations(
            VERSION, nodes, (_link(),), labels=labels, context=context
        )
        rows = await read_rows(
            await repository.database_for(context),
            "MATCH (node:KnowledgeNode) WHERE node.tenant_id = $tenant_id "
            "AND node.harbor_tenant_id = $harbor_tenant_id "
            "AND node.harbor_project_id = $harbor_project_id "
            "AND node.harbor_source_id = $harbor_source_id "
            "RETURN count(node) AS labelled",
            {"tenant_id": TENANT, **LABELS.payload()},
        )
        assert rows == [{"labelled": len(nodes)}]
    finally:
        database = await repository.database_for(context, write=True)
        await database.graph.delete()
        await repository.close()


@pytest.mark.asyncio
async def test_live_placeholder_from_another_scope_keeps_the_real_nodes_labels(
    acl_falkordb_url: str,
) -> None:
    """A placeholder another scope writes for a real node leaves its three labels.

    Kills the mutant where the placeholder statement's ``ON MATCH`` sets ``node = row``
    whatever the stored node is: the real node would then hold the tenant label only.
    """
    repository = FalkorKnowledgeGraphRepository(_config(acl_falkordb_url))
    context = StorageOperationContext.system(TENANT)
    real = _issue_node()
    placeholder = real.model_copy(update={"attributes": {"placeholder": True}})
    other_scope = GraphWriteLabels(SourceLabels(TENANT, "prj_live", "src_other"), "scope-other")
    await repository.connect()
    try:
        await repository.write_projection(
            (real,), (), labels=GraphWriteLabels(LABELS, SCOPE), context=context
        )
        await repository.write_projection((placeholder,), (), labels=other_scope, context=context)
        rows = await read_rows(
            await repository.database_for(context),
            "MATCH (node:KnowledgeNode {node_key: $node_key}) "
            "WHERE node.tenant_id = $tenant_id "
            "RETURN node.harbor_tenant_id AS harbor_tenant_id, "
            "node.harbor_project_id AS harbor_project_id, "
            "node.harbor_source_id AS harbor_source_id, "
            "node.placeholder AS placeholder",
            {"node_key": real.node_key, "tenant_id": TENANT},
        )
        assert rows == [{**LABELS.payload(), "placeholder": None}]
    finally:
        database = await repository.database_for(context, write=True)
        await database.graph.delete()
        await repository.close()


@pytest.mark.asyncio
async def test_live_external_stub_belongs_to_no_project(acl_falkordb_url: str) -> None:
    """A stub two projects link to holds the tenant label only, whichever wrote it last.

    Kills the mutant that labels the stub as its writer's: the second project would then
    own a node the first one also links to.
    """
    repository = FalkorKnowledgeGraphRepository(_config(acl_falkordb_url))
    context = StorageOperationContext.system(TENANT)
    stub = _issue_node().model_copy(update={"attributes": {"placeholder": True, "external": True}})
    other_stub = stub.model_copy(update={"source_scope_id": "scope-other"})
    other_labels = GraphWriteLabels(SourceLabels(TENANT, "prj_other", "src_other"), "scope-other")
    await repository.connect()
    try:
        await repository.write_projection(
            (stub,), (), labels=GraphWriteLabels(LABELS, SCOPE), context=context
        )
        await repository.write_projection((other_stub,), (), labels=other_labels, context=context)
        rows = await read_rows(
            await repository.database_for(context),
            "MATCH (node:KnowledgeNode {node_key: $node_key}) "
            "WHERE node.tenant_id = $tenant_id "
            "RETURN node.harbor_tenant_id AS tenant, node.harbor_project_id AS project, "
            "node.harbor_source_id AS source",
            {"node_key": stub.node_key, "tenant_id": TENANT},
        )
        assert rows == [{"tenant": TENANT, "project": None, "source": None}]
    finally:
        database = await repository.database_for(context, write=True)
        await database.graph.delete()
        await repository.close()
