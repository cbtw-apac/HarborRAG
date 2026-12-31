"""FalkorDB knowledge-graph repository.

The port surface lives here; the Cypher and the row handling live in focused sibling
modules (`knowledge_provisioning`, `knowledge_writes`, `knowledge_queries`,
`knowledge_admin`, `knowledge_labels`) so each has a single reason to change.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from harborrag_adapters.repositories.graph.falkordb import (
    knowledge_admin,
    knowledge_labels,
    knowledge_node_resolution,
    knowledge_provisioning,
    knowledge_queries,
    knowledge_repair,
    knowledge_support,
    knowledge_writes,
)
from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_adapters.repositories.graph.falkordb.config import FalkorDBGraphConfig
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphNodeRecord,
    GraphProjectionVerification,
    GraphSchemaMigrationVerification,
    KnowledgeGraphTraversal,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.indexing import require_graph_access
from harborrag_core.ports.labels import NO_GRAPH_RECORDS, GraphLabelSelection
from harborrag_core.retrieval import (
    GraphAccessScope,
    GraphNodeResolutionQuery,
    GraphNodeResolutionResult,
    GraphPathQuery,
    GraphPathResult,
    GraphSubgraphQuery,
    GraphTripletQuery,
    GraphTripletResult,
)
from harborrag_core.storage import StorageOperationContext

from .tenant_pool import GraphClientFactory, TenantGraphClientPool


class FalkorKnowledgeGraphRepository:
    """Persist the rebuildable, version-addressed HarborRAG knowledge graph.

    Args:
        config: Connection settings and the graph key layout.
        client: A connected client to use for every tenant, mostly in tests.
        client_factory: Builds one client per tenant graph when tenants are isolated.
    """

    def __init__(
        self,
        config: FalkorDBGraphConfig,
        *,
        client: FalkorDBClient | None = None,
        client_factory: GraphClientFactory | None = None,
    ) -> None:
        self._config = config
        self._pool = TenantGraphClientPool(
            config,
            client=client,
            factory=client_factory,
            provisioner=knowledge_provisioning.provision_graph,
        )

    async def connect(self, *, provision: bool = True) -> None:
        """Connect, and create the indexes and constraints unless ``provision`` is off."""
        await self._pool.connect(provision=provision)

    async def close(self) -> None:
        """Close every tenant client."""
        await self._pool.close()

    async def provision(self, context: StorageOperationContext | None = None) -> None:
        """Create the indexes and constraints of one tenant's graph, or of the shared one."""
        await self._pool.provision(context)

    async def database_for(
        self, context: StorageOperationContext, *, write: bool = False
    ) -> FalkorDBClient:
        """Return the client of the context's tenant graph, a writable one if asked."""
        return await self._pool.database_for(context, write=write)

    async def write_projection(
        self,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Idempotently stage labelled nodes before their parameterized relations.

        Every row is labelled before the first statement runs.

        Args:
            nodes: Nodes of one document version's projection.
            relations: Relations between those nodes.
            labels: The writer's labels and its own source scope.
            context: Storage context of the tenant that owns the records.
        """
        await knowledge_writes.write_projection(
            await self.database_for(context, write=True),
            nodes,
            relations,
            labels=labels,
            context=context,
        )

    async def upsert_nodes(
        self,
        nodes: Sequence[GraphNodeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Merge labelled nodes, one round trip per node label.

        Args:
            nodes: Nodes to merge.
            labels: The writer's labels and its own source scope.
            context: Storage context of the tenant that owns the nodes.
        """
        await knowledge_writes.upsert_nodes(
            await self.database_for(context, write=True), nodes, labels=labels, context=context
        )

    async def upsert_relations(
        self,
        relations: Sequence[GraphEdgeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Merge labelled relations between stored nodes, one round trip per type.

        Args:
            relations: Relations to merge.
            labels: The writer's labels and its own source scope.
            context: Storage context of the tenant that owns the relations.
        """
        await knowledge_writes.upsert_relations(
            await self.database_for(context, write=True),
            relations,
            labels=labels,
            context=context,
        )

    async def verify_projection(
        self,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> GraphProjectionVerification:
        """Read the staged records back and compare them with what was written."""
        return await knowledge_writes.verify_projection(
            await self.database_for(context),
            nodes,
            relations,
            context=context,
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
        """Return the bounded neighbourhood of one node inside the caller's access scope.

        The scope is checked before the tenant's graph client is opened.
        """
        access = knowledge_support.access_parameters(access_scope)
        return await knowledge_queries.traverse(
            await self.database_for(context),
            start_node_key,
            bounds=knowledge_queries.TraversalBounds(
                max_depth=max_depth,
                max_nodes=max_nodes,
                direction=direction,
            ),
            access=access,
            context=context,
        )

    async def search_triplets(
        self,
        query: GraphTripletQuery,
        *,
        context: StorageOperationContext,
    ) -> GraphTripletResult:
        """Return the subject-predicate-object triplets that match the query.

        The query's scope is checked before the tenant's graph client is opened.
        """
        require_graph_access(query.access_scope)
        return await knowledge_queries.search_triplets(
            await self.database_for(context), query, context=context
        )

    async def find_paths(
        self,
        query: GraphPathQuery,
        *,
        context: StorageOperationContext,
    ) -> GraphPathResult:
        """Return the shortest paths between the query's two nodes.

        The query's scope is checked before the tenant's graph client is opened.
        """
        require_graph_access(query.access_scope)
        return await knowledge_queries.find_paths(
            await self.database_for(context), query, context=context
        )

    async def expand_subgraph(
        self,
        query: GraphSubgraphQuery,
        *,
        context: StorageOperationContext,
    ) -> KnowledgeGraphTraversal:
        """Return the bounded subgraph around the query's nodes.

        The query's scope is checked before the tenant's graph client is opened.
        """
        require_graph_access(query.access_scope)
        return await knowledge_queries.expand_subgraph(
            await self.database_for(context), query, context=context
        )

    async def resolve_nodes(
        self,
        query: GraphNodeResolutionQuery,
        *,
        context: StorageOperationContext,
    ) -> GraphNodeResolutionResult:
        """Return the nodes a key, identifier or title selects.

        The query's scope is checked before the tenant's graph client is opened.
        """
        require_graph_access(query.access_scope)
        return await knowledge_node_resolution.resolve_knowledge_nodes(
            await self.database_for(context), query, context=context
        )

    async def delete_relations(
        self,
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Retract relations, leaving their now-edgeless far ends for cleanup to reap."""
        if not relations:
            return
        await knowledge_writes.delete_relations(
            await self.database_for(context, write=True), relations, context=context
        )

    async def delete_version(
        self,
        document_version_id: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the records one document version owns."""
        await knowledge_admin.delete_version(
            await self.database_for(context, write=True),
            document_version_id,
            context=context,
        )

    async def replace_source_relations(
        self,
        document_version_id: str,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Write and verify the version's labelled native links, then retract the rest.

        Args:
            document_version_id: Version whose native links are replaced.
            nodes: Endpoints of the new links.
            relations: The version's complete set of native links.
            labels: The writer's labels and its own source scope.
            context: Storage context of the tenant that owns the records.
        """
        await knowledge_repair.replace_source_relations(
            await self.database_for(context, write=True),
            knowledge_repair.NativeLinkReplacement(
                document_version_id=document_version_id,
                nodes=nodes,
                relations=relations,
                labels=labels,
            ),
            context=context,
        )

    async def retire_legacy_source_relations(
        self,
        source_scope_id: str,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Verify rebuilt scope manifests before deleting unsupported legacy assertions."""
        await knowledge_repair.retire_legacy_source_relations(
            await self.database_for(context, write=True),
            source_scope_id,
            nodes,
            relations,
            context=context,
        )

    async def delete_source_item(
        self,
        source_item_node_key: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete one source item, its versions and the links that touch it."""
        await knowledge_admin.delete_source_item(
            await self.database_for(context, write=True),
            source_item_node_key,
            context=context,
        )

    async def prune_external_stubs(
        self,
        *,
        context: StorageOperationContext,
        grace_seconds: int = 3600,
    ) -> int:
        """Delete external link-target stubs nothing references; return how many."""
        return await knowledge_admin.prune_external_stubs(
            await self.database_for(context, write=True),
            context=context,
            grace_seconds=grace_seconds,
        )

    async def delete_source_scope(
        self,
        source_scope_id: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete a source scope's records and leave shared external stubs for pruning."""
        await knowledge_admin.delete_source_scope(
            await self.database_for(context, write=True),
            source_scope_id,
            context=context,
        )

    async def verify_schema_v2_migration(
        self,
        *,
        evidence_chunk_ids: Sequence[str],
        active_source_item_node_keys: Sequence[str],
        context: StorageOperationContext,
    ) -> GraphSchemaMigrationVerification:
        """Check that every active chunk and source item exists in the schema-v2 graph."""
        return await knowledge_admin.verify_schema_v2_migration(
            await self.database_for(context),
            evidence_chunk_ids=tuple(evidence_chunk_ids),
            active_source_item_node_keys=tuple(active_source_item_node_keys),
            context=context,
        )

    async def delete_legacy_tenant_projection(
        self,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the tenant's records written before graph schema v2."""
        await knowledge_admin.delete_legacy_tenant_projection(
            await self.database_for(context, write=True),
            context=context,
        )

    async def tenant_projection_counts(
        self,
        *,
        context: StorageOperationContext,
    ) -> tuple[int, int]:
        """Return how many nodes and relations the tenant's projection holds."""
        return await knowledge_admin.tenant_projection_counts(
            await self.database_for(context), context=context
        )

    async def delete_tenant_projection(
        self,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the tenant's whole projection."""
        await knowledge_admin.delete_tenant_projection(
            await self.database_for(context, write=True), context=context
        )

    async def count_mislabelled(
        self,
        labels: SourceLabels,
        selection: GraphLabelSelection,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Count the selected records missing a label or holding another, one read per family."""
        return await knowledge_labels.count_mislabelled(
            await self.database_for(context), labels, selection, context=context
        )

    async def stamp(
        self,
        labels: SourceLabels,
        selection: GraphLabelSelection,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Set the labels on the selected mislabelled records, one statement per family."""
        return await knowledge_labels.stamp(
            await self.database_for(context, write=True), labels, selection, context=context
        )

    async def count_unlabelled(
        self,
        *,
        known_source_ids: Collection[str],
        reported: GraphLabelSelection = NO_GRAPH_RECORDS,
        context: StorageOperationContext,
    ) -> int:
        """Count the records lacking a known source label that ``reported`` does not select."""
        return await knowledge_labels.count_unlabelled(
            await self.database_for(context),
            known_source_ids=known_source_ids,
            reported=reported,
            context=context,
        )

    async def count_tenant_records_mislabelled(self, *, context: StorageOperationContext) -> int:
        """Count the TENANT-owned and placeholder records lacking the tenant label."""
        return await knowledge_labels.count_tenant_records_mislabelled(
            await self.database_for(context), context=context
        )

    async def stamp_tenant_records(self, *, context: StorageOperationContext) -> int:
        """Set the tenant label alone on the TENANT-owned and placeholder records lacking it."""
        return await knowledge_labels.stamp_tenant_records(
            await self.database_for(context, write=True), context=context
        )
