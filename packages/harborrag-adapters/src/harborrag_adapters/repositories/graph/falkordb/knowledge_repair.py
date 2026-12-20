"""Reconcile native link supports without guessing previous endpoint identities."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from harborrag_core.ingestion import GRAPH_SCHEMA_VERSION, GraphEdgeRecord, GraphNodeRecord
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.storage import StorageOperationContext

from . import knowledge_writes
from .client import FalkorDBClient
from .knowledge_support import relationship_types_matching


@dataclass(frozen=True, slots=True)
class NativeLinkReplacement:
    """The complete new set of one version's native links, with the labels to write them.

    Attributes:
        document_version_id: Version whose native links are replaced.
        nodes: Endpoints of the new links.
        relations: The version's complete set of native links; may be empty.
        labels: The writer's labels and its own source scope.
    """

    document_version_id: str
    nodes: Sequence[GraphNodeRecord]
    relations: Sequence[GraphEdgeRecord]
    labels: GraphWriteLabels


async def replace_source_relations(
    database: FalkorDBClient,
    replacement: NativeLinkReplacement,
    *,
    context: StorageOperationContext,
) -> None:
    """Upsert/verify before retraction; retries converge and never delete other supports.

    Replacement is eventually consistent across graph statements. A failed write
    leaves prior links available for retry. The serving validator independently
    rejects this entire owner version if publication has since superseded it. The
    upsert stamps the labels the release stamped, because ``SET node = row`` would
    otherwise erase them.

    Args:
        database: Graph to write to.
        replacement: The version, its new links and their endpoints, and the labels.
        context: Storage context of the tenant that owns the records.
    """
    document_version_id = replacement.document_version_id
    nodes, relations = replacement.nodes, replacement.relations
    if not document_version_id.strip():
        raise ValueError("source relation replacement requires a document version")
    if any(
        str(relation.document_version_id) != document_version_id
        or relation.attributes.get("source_relation") is not True
        for relation in relations
    ):
        raise ValueError("replacement must contain only the named version's native link supports")
    await knowledge_writes.write_projection(
        database, nodes, relations, labels=replacement.labels, context=context
    )
    verification = await knowledge_writes.verify_projection(
        database, nodes, relations, context=context
    )
    if not verification.valid:
        raise ValueError("source relation replacement failed verification")
    predicate = """
        relation.document_version_id = $document_version_id
          AND relation.tenant_id = $tenant_id
          AND relation.graph_schema_version = $graph_schema_version
          AND relation.ownership_scope = 'DOCUMENT_VERSION'
          AND relation.source_relation = true
          AND NOT relation.relation_id IN $retained_ids
        """
    parameters = {
        "tenant_id": str(context.tenant_id),
        "graph_schema_version": GRAPH_SCHEMA_VERSION,
        "document_version_id": document_version_id,
        "retained_ids": [relation.relation_id for relation in relations],
    }
    # Typed, so each statement uses its type's document_version_id index: relation
    # repair runs this once per document, and untyped it walked every edge each time.
    for relationship_type in await relationship_types_matching(database, predicate, parameters):
        await database.write(
            f"MATCH ()-[relation:{relationship_type}]->() WHERE {predicate} DELETE relation",
            parameters,
        )


async def retire_legacy_source_relations(
    database: FalkorDBClient,
    source_scope_id: str,
    nodes: Sequence[GraphNodeRecord],
    relations: Sequence[GraphEdgeRecord],
    *,
    context: StorageOperationContext,
) -> None:
    """Finish a scoped rebuild; the caller supplies the complete active manifest set.

    Only legacy unowned assertions are removed. Canonical artifacts, modern
    supports, stable identities and other scopes are untouched. Call after
    reindex and source repair, with the scope's document publication quiesced.
    """
    if not source_scope_id.strip() or not nodes or not relations:
        raise ValueError("legacy retirement requires a named scope and rebuilt manifests")
    if any(
        relation.source_scope_id != source_scope_id
        or str(relation.owner_id) != str(context.tenant_id)
        or (
            relation.relation_type.value != "has_data_source"
            and relation.document_version_id is None
        )
        for relation in relations
    ):
        raise ValueError("legacy retirement requires modern supports from the named tenant/scope")
    verification = await knowledge_writes.verify_projection(
        database, nodes, relations, context=context
    )
    if not verification.valid:
        raise ValueError("rebuilt source manifests failed verification")
    await database.write(
        """
        MATCH ()-[relation]->()
        WHERE relation.tenant_id = $tenant_id
          AND relation.graph_schema_version = $graph_schema_version
          AND relation.source_scope_id = $source_scope_id
          AND relation.ownership_scope = 'SOURCE_SCOPE'
          AND relation.relation_type <> 'has_data_source'
        DELETE relation
        """,
        {
            "tenant_id": str(context.tenant_id),
            "graph_schema_version": GRAPH_SCHEMA_VERSION,
            "source_scope_id": source_scope_id,
        },
    )
