"""title_key is derived from title in exactly one place, so the two cannot drift."""

from __future__ import annotations

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_adapters.repositories.graph.falkordb.knowledge_writes import _node_row
from harborrag_core.ingestion import (
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.storage import StorageOperationContext

from .fakes import FakeFalkorDBClient

pytestmark = pytest.mark.unit

CONTEXT = StorageOperationContext.system("tenant-a")
LABELS = GraphWriteLabels(SourceLabels("tenant-a", "prj_pages", "src_pages"), "scope-a")


def _node(*, placeholder: bool = False) -> GraphNodeRecord:
    """Return a Confluence page node of ``scope-a``, as a placeholder if asked."""
    return GraphNodeRecord(
        node_key="node-1",
        node_kind=KnowledgeNodeKind.SOURCE_ENTITY,
        entity_type=GraphEntityType.CONFLUENCE_PAGE,
        logical_id="91980256",
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id="tenant-a",
        source_scope_id="scope-a",
        title="Handover Document",
        attributes={"placeholder": True} if placeholder else {},
    )


def test_the_written_row_carries_no_precomputed_title_key() -> None:
    """The node row leaves ``title_key`` for the store to derive."""
    # The store derives it from the final title; a second Python computation is dead for
    # ordinary nodes and silently authoritative for placeholders -- two sources, one truth.
    assert "title_key" not in _node_row(_node(), labels=LABELS, tenant_id="tenant-a")


@pytest.mark.asyncio
async def test_both_write_paths_derive_title_key_from_the_stored_title() -> None:
    """The concrete and the placeholder write both derive ``title_key`` in Cypher."""
    client = FakeFalkorDBClient()
    repository = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(),
        client=client,  # type: ignore[arg-type]
    )

    await repository.upsert_nodes(
        [_node(), _node(placeholder=True)], labels=LABELS, context=CONTEXT
    )

    statements = [statement for statement, _ in client.write_calls if "MERGE" in statement]
    assert len(statements) == 2
    for statement in statements:
        assert "node.title_key = toLower(node.title)" in statement
