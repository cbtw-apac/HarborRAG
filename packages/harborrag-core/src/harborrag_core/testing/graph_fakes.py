"""In-memory KnowledgeGraphRepositoryPort, kept beside the port it implements.

The port is where the graph contract is written down, so this is where a change to it
gets its first exercise -- before any adapter, and without a FalkorDB. The conformance
binding at the bottom of the module is the part that catches a port method nobody
implemented: mypy checks it on every run.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphNodeRecord,
    GraphOwnershipScope,
    GraphProjectionVerification,
    GraphSchemaMigrationVerification,
    KnowledgeGraphTraversal,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels, require_tenant_labels
from harborrag_core.ports.indexing import KnowledgeGraphRepositoryPort, require_graph_access
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.schemas.storage import StorageOperationContext


@dataclass(slots=True)
class FakeKnowledgeGraphRepository:
    """Hold one tenant's projection in two dicts, keyed the way the real store keys it.

    Nodes are keyed by ``node_key`` and relations by ``relation_id``, so writes merge and
    re-writes are idempotent, which is what the FalkorDB repository's ``MERGE`` gives.
    Labels are worked out for every record before any is stored, as the adapter does, and
    a placeholder never replaces a concrete node or that node's labels.

    Attributes:
        nodes: Stored nodes by node key.
        relations: Stored relations by relation ID.
        retracted_relations: Every relation ``delete_relations`` was asked to retract.
        labels_by_key: Label properties of each stored record, by node key or relation ID.
    """

    nodes: dict[str, GraphNodeRecord] = field(default_factory=dict)
    relations: dict[str, GraphEdgeRecord] = field(default_factory=dict)
    retracted_relations: list[GraphEdgeRecord] = field(default_factory=list)
    labels_by_key: dict[str, dict[str, str]] = field(default_factory=dict)

    async def connect(self) -> None:
        """Do nothing: there is no connection."""
        return None

    async def close(self) -> None:
        """Do nothing: there is no connection."""
        return None

    async def write_projection(
        self,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Store the records and their labels once every record could be labelled."""
        self._require_tenant(context, (node.owner_id for node in nodes))
        self._require_tenant(context, (relation.owner_id for relation in relations))
        write = labelled_write(self.nodes, nodes, relations, labels=labels, context=context)
        self.nodes.update((node.node_key, node) for node in write.nodes)
        self.relations.update((relation.relation_id, relation) for relation in relations)
        self.labels_by_key.update(write.labels_by_key)

    async def verify_projection(
        self,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> GraphProjectionVerification:
        """Report which of the records are missing from the store."""
        del context
        missing_nodes = tuple(
            sorted(node.node_key for node in nodes if node.node_key not in self.nodes)
        )
        missing_relations = tuple(
            sorted(
                relation.relation_id
                for relation in relations
                if relation.relation_id not in self.relations
            )
        )
        return GraphProjectionVerification(
            valid=not (missing_nodes or missing_relations),
            expected_node_count=len(nodes),
            actual_node_count=len(nodes) - len(missing_nodes),
            expected_relation_count=len(relations),
            actual_relation_count=len(relations) - len(missing_relations),
            missing_node_keys=missing_nodes,
            missing_relation_ids=missing_relations,
        )

    async def traverse(  # noqa: PLR0913 - mirrors KnowledgeGraphRepositoryPort
        self,
        start_node_key: str,
        *,
        max_depth: int,
        max_nodes: int,
        direction: str,
        access_scope: GraphAccessScope,
        context: StorageOperationContext,
    ) -> KnowledgeGraphTraversal:
        """Return the node's direct neighbours, in either direction.

        One undirected hop is all a fake needs to show that an edgeless node reaches
        nothing, which the retraction contract depends on. A missing or tenant-shared
        scope is refused, as FalkorDB refuses it. An accepted scope does not filter the
        neighbours.
        """
        require_graph_access(access_scope)
        del max_depth, direction, context
        reached = tuple(
            relation
            for relation in self.relations.values()
            if start_node_key in (relation.source_node_key, relation.target_node_key)
        )
        keys = {start_node_key} | {
            node_key
            for relation in reached
            for node_key in (relation.source_node_key, relation.target_node_key)
        }
        if not reached:
            return KnowledgeGraphTraversal(nodes=(), relations=())
        nodes = tuple(self.nodes[key] for key in sorted(keys) if key in self.nodes)
        return KnowledgeGraphTraversal(
            nodes=nodes[:max_nodes],
            relations=reached,
            truncated=len(nodes) > max_nodes,
        )

    async def delete_relations(
        self,
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Retract relations by relation_id and leave every node in place.

        Relations only, matching the FalkorDB repository. A far end left edgeless is not
        deleted, because deciding that from its degree races a concurrent projection that
        has staged the same placeholder without its relation yet; an edgeless node is
        unreachable by ``traverse`` above, so cleanup can reap it later.
        """
        self._require_tenant(context, (relation.owner_id for relation in relations))
        self.retracted_relations.extend(relations)
        for relation in relations:
            self.relations.pop(relation.relation_id, None)

    async def delete_version(
        self,
        document_version_id: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the version's nodes and relations and every relation touching them."""
        del context
        removed = {
            key
            for key, node in self.nodes.items()
            if str(node.document_version_id) == document_version_id
        }
        self.nodes = {key: node for key, node in self.nodes.items() if key not in removed}
        self.relations = {
            key: relation
            for key, relation in self.relations.items()
            if str(relation.document_version_id) != document_version_id
        }
        self._drop_relations_touching(removed)

    async def replace_source_relations(
        self,
        document_version_id: str,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Write the new links with their labels, then retract the version's other links."""
        await self.write_projection(nodes, relations, labels=labels, context=context)
        retained = {relation.relation_id for relation in relations}
        obsolete = tuple(
            relation
            for relation in self.relations.values()
            if relation.owner_id == context.tenant_id
            and str(relation.document_version_id) == document_version_id
            and relation.attributes.get("source_relation") is True
            and relation.relation_id not in retained
        )
        await self.delete_relations(obsolete, context=context)

    async def prune_external_stubs(
        self,
        *,
        context: StorageOperationContext,
        grace_seconds: int = 3600,
    ) -> int:
        """In-memory twin: no clock, so the grace period is not modelled."""
        del grace_seconds
        referenced = {
            key
            for relation in self.relations.values()
            for key in (relation.source_node_key, relation.target_node_key)
        }
        stale = [
            key
            for key, node in self.nodes.items()
            if node.owner_id == context.tenant_id
            and node.attributes.get("external") is True
            and key not in referenced
        ]
        for key in stale:
            del self.nodes[key]
        return len(stale)

    async def retire_legacy_source_relations(
        self,
        source_scope_id: str,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Retract the scope's legacy relations once the rebuilt records are all present."""
        verification = await self.verify_projection(nodes, relations, context=context)
        if not verification.valid:
            raise ValueError("rebuilt source manifests failed verification")
        obsolete = tuple(
            relation
            for relation in self.relations.values()
            if relation.owner_id == context.tenant_id
            and relation.source_scope_id == source_scope_id
            and relation.ownership_scope == GraphOwnershipScope.SOURCE_SCOPE
            and relation.relation_type.value != "has_data_source"
        )
        await self.delete_relations(obsolete, context=context)

    async def delete_source_item(
        self,
        source_item_node_key: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the item's versions, the item and the relations touching it."""
        versions = {
            str(relation.document_version_id)
            for relation in self.relations.values()
            if relation.source_node_key == source_item_node_key
            and relation.relation_type.value == "has_version"
            and relation.owner_id == context.tenant_id
        }
        for version_id in versions:
            await self.delete_version(version_id, context=context)
        self.nodes.pop(source_item_node_key, None)
        self._drop_relations_touching({source_item_node_key})

    async def delete_source_scope(
        self,
        source_scope_id: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the scope's relations and nodes, keeping shared external stubs.

        As in the FalkorDB store, an external stub is shared by every scope linking its
        item. Only this scope's relations to it go, and an orphan is left for
        ``prune_external_stubs``.
        """
        del context
        self.relations = {
            key: relation
            for key, relation in self.relations.items()
            if relation.source_scope_id != source_scope_id
        }
        removed = {
            key
            for key, node in self.nodes.items()
            if node.source_scope_id == source_scope_id
            and node.attributes.get("external") is not True
        }
        self.nodes = {key: node for key, node in self.nodes.items() if key not in removed}
        self._drop_relations_touching(removed)

    async def verify_schema_v2_migration(
        self,
        *,
        evidence_chunk_ids: Sequence[str],
        active_source_item_node_keys: Sequence[str],
        context: StorageOperationContext,
    ) -> GraphSchemaMigrationVerification:
        """Report which chunks and source items are missing from the store."""
        del context
        missing = tuple(
            sorted(chunk_id for chunk_id in evidence_chunk_ids if chunk_id not in self.nodes)
        )
        invalid = tuple(
            sorted(key for key in active_source_item_node_keys if key not in self.nodes)
        )
        return GraphSchemaMigrationVerification(
            valid=not (missing or invalid),
            missing_chunk_ids=missing,
            invalid_source_item_ids=invalid,
        )

    async def delete_legacy_tenant_projection(
        self,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Do nothing: the fake holds no pre-v2 records."""
        del context

    async def tenant_projection_counts(
        self,
        *,
        context: StorageOperationContext,
    ) -> tuple[int, int]:
        """Return how many nodes and relations are stored."""
        del context
        return (len(self.nodes), len(self.relations))

    async def delete_tenant_projection(
        self,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete every node and relation."""
        del context
        self.nodes.clear()
        self.relations.clear()

    def _drop_relations_touching(self, node_keys: set[str]) -> None:
        """Delete every relation with an endpoint among ``node_keys``."""
        self.relations = {
            key: relation
            for key, relation in self.relations.items()
            if relation.source_node_key not in node_keys
            and relation.target_node_key not in node_keys
        }

    @staticmethod
    def _require_tenant(context: StorageOperationContext, owners: Iterable[object]) -> None:
        """Reject a cross-tenant record, the way the FalkorDB repository does."""
        for owner_id in owners:
            if str(owner_id) != str(context.tenant_id):
                raise ValueError("graph record owner does not match storage tenant context")


@dataclass(frozen=True, slots=True)
class LabelledWrite:
    """What one projection write stores, merged the way the FalkorDB repository merges it.

    Attributes:
        nodes: Nodes the write stores. A placeholder never replaces a concrete node,
            whether that node was stored before or comes in the same write.
        labels_by_key: Label properties the write stores, by node key or relation ID.
    """

    nodes: tuple[GraphNodeRecord, ...]
    labels_by_key: dict[str, dict[str, str]]


def labelled_write(
    stored: Mapping[str, GraphNodeRecord],
    nodes: Sequence[GraphNodeRecord],
    relations: Sequence[GraphEdgeRecord],
    *,
    labels: GraphWriteLabels,
    context: StorageOperationContext,
) -> LabelledWrite:
    """Label every record of one write by rule GL and return what the write stores.

    Graph fakes call it before storing anything, so a refused record writes nothing, as
    in the FalkorDB repository. A placeholder that meets a concrete node leaves the node
    and its labels as they are, as the repository's ``ON MATCH`` guard does.

    Args:
        stored: Nodes the fake already holds, by node key.
        nodes: Nodes of one write.
        relations: Relations of the same write.
        labels: The writer's labels and its own source scope.
        context: Storage context of the tenant that owns the records.

    Returns:
        The nodes the write stores, with the labels of those nodes and of every relation.

    Raises:
        SourceLabelsInvalidError: A record cannot be labelled for this writer, or the
            labels belong to another tenant than ``context``.
    """
    require_tenant_labels(labels.labels, str(context.tenant_id))
    labelled_nodes = [
        (
            node,
            labels.for_record(
                ownership_scope=node.ownership_scope,
                source_scope_id=node.source_scope_id,
                placeholder=_is_placeholder(node),
                external=node.attributes.get("external") is True,
            ),
        )
        for node in nodes
    ]
    labels_by_key = {
        relation.relation_id: labels.for_record(
            ownership_scope=relation.ownership_scope,
            source_scope_id=relation.source_scope_id,
            placeholder=False,
            external=False,
        )
        for relation in relations
    }
    concrete_keys = {node.node_key for node in nodes if not _is_placeholder(node)}
    concrete_keys.update(key for key, node in stored.items() if not _is_placeholder(node))
    kept = [
        (node, stamped)
        for node, stamped in labelled_nodes
        if not (_is_placeholder(node) and node.node_key in concrete_keys)
    ]
    labels_by_key.update((node.node_key, stamped) for node, stamped in kept)
    return LabelledWrite(nodes=tuple(node for node, _ in kept), labels_by_key=labels_by_key)


def _is_placeholder(node: GraphNodeRecord) -> bool:
    """Return whether the node only stands in for another scope's item."""
    return node.attributes.get("placeholder") is True


_CONFORMS: KnowledgeGraphRepositoryPort = FakeKnowledgeGraphRepository()
"""Fails mypy when a port method has no implementation here, on every run."""
