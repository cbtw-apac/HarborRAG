"""Provider-independent persistence ports required by engine indexing.

Records written through these ports can be rebuilt from the canonical store. Every graph
write carries the writer's labels, so no node or relation is stored without them. Every
graph read, and every graph double, runs ``require_graph_access`` before its store.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphNodeRecord,
    GraphProjectionVerification,
    GraphSchemaMigrationVerification,
    KnowledgeGraphTraversal,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.schemas.vector import (
    VectorFilter,
    VectorIndexRecord,
    VectorIndexScanPage,
    VectorIndexSpec,
)

GRAPH_ACCESS_REQUIRED_MESSAGE = "graph read requires the caller's access scope"
"""Message of the refusal a graph read gives a missing or tenant-shared scope."""


def require_graph_access(access_scope: object) -> GraphAccessScope:
    """Return ``access_scope`` when a graph read may run under it, or refuse.

    The graph store and its test doubles share this rule, so a double cannot accept
    a scope the store refuses. An empty scope is accepted and reads nothing.

    Args:
        access_scope: The caller's scope. ``None``, a tenant-shared scope and any other
            value are refused.

    Returns:
        ``access_scope`` unchanged.

    Raises:
        HarborAccessFilterRequiredError: ``access_scope`` is missing or tenant-shared.
    """
    match access_scope:
        case GraphAccessScope(tenant_shared=False) as granted:
            return granted
        case _:
            raise HarborAccessFilterRequiredError(GRAPH_ACCESS_REQUIRED_MESSAGE)


class VectorIndexRepositoryPort(Protocol):
    """Persist and read provider-independent records in logical indexes."""

    async def ensure_index(
        self,
        spec: VectorIndexSpec,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Create the logical index, or bring an existing one in line with ``spec``."""
        ...

    async def upsert_records(
        self,
        index_name: str,
        records: Sequence[VectorIndexRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Insert or replace records by ID; writing the same records again changes nothing."""
        ...

    async def get_records(
        self,
        index_name: str,
        ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> list[VectorIndexRecord]:
        """Return the stored records among ``ids``; unknown IDs are left out."""
        ...

    async def delete_records(
        self,
        index_name: str,
        ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete records by ID; an unknown ID is ignored."""
        ...

    async def scan_records(
        self,
        index_name: str,
        *,
        limit: int,
        cursor: str | None,
        filters: VectorFilter | None = None,
        context: StorageOperationContext,
    ) -> VectorIndexScanPage:
        """Return one page of records matching ``filters``, starting after ``cursor``."""
        ...


class KnowledgeGraphRepositoryPort(Protocol):
    """Persist, verify, and read version-addressed knowledge projections."""

    async def connect(self) -> None:
        """Open the connection to the graph store."""
        ...

    async def close(self) -> None:
        """Close the connection to the graph store."""
        ...

    async def write_projection(
        self,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Stage nodes, then their relations, each stamped with its labels by rule GL.

        Idempotent. Every record's labels are worked out before the first write, so a
        record ``labels`` refuses leaves the store untouched.

        Args:
            nodes: Nodes of one document version's projection.
            relations: Relations between those nodes.
            labels: The writer's labels and its own source scope.
            context: Storage context of the tenant that owns the records.

        Raises:
            SourceLabelsInvalidError: A record cannot be labelled for this writer, or
                ``labels`` belong to another tenant than ``context``.
        """
        ...

    async def verify_projection(
        self,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> GraphProjectionVerification:
        """Read the staged records back and compare them with what was written."""
        ...

    async def traverse(  # noqa: PLR0913 - the walk's bounds, the caller's scope and the tenant
        self,
        start_node_key: str,
        *,
        max_depth: int,
        max_nodes: int,
        direction: str,
        access_scope: GraphAccessScope,
        context: StorageOperationContext,
    ) -> KnowledgeGraphTraversal:
        """Return the bounded neighbourhood of one node, inside the caller's access scope.

        A path is walked only when every node and relation on it is inside
        ``access_scope``. The scope is checked before any read.

        Args:
            start_node_key: Node the walk starts from.
            max_depth: Most relations on one walked path.
            max_nodes: Most nodes returned; more marks the result truncated.
            direction: ``outgoing``, ``incoming`` or ``both``.
            access_scope: The documents and source scopes the caller may read.
            context: Storage context of the tenant whose graph is read.

        Returns:
            The walked nodes and relations, and whether ``max_nodes`` cut them.

        Raises:
            HarborAccessFilterRequiredError: ``access_scope`` is missing or tenant-shared.
        """
        ...

    async def delete_relations(
        self,
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Retract relations by ID and leave every node in place."""
        ...

    async def replace_source_relations(
        self,
        document_version_id: str,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        labels: GraphWriteLabels,
        context: StorageOperationContext,
    ) -> None:
        """Verify new native link supports, then retract this version's obsolete links.

        The new nodes and links are written with their labels, as ``write_projection``
        writes them, so a repair never strips the labels a release stamped.

        Args:
            document_version_id: Version whose native links are replaced.
            nodes: Endpoints of the new links.
            relations: The version's complete set of native links; may be empty.
            labels: The writer's labels and its own source scope.
            context: Storage context of the tenant that owns the records.

        Raises:
            SourceLabelsInvalidError: A record cannot be labelled for this writer, or
                ``labels`` belong to another tenant than ``context``.
        """
        ...

    async def prune_external_stubs(
        self,
        *,
        context: StorageOperationContext,
        grace_seconds: int = 3600,
    ) -> int:
        """Delete external link-target stubs nothing references; return how many."""
        ...

    async def retire_legacy_source_relations(
        self,
        source_scope_id: str,
        nodes: Sequence[GraphNodeRecord],
        relations: Sequence[GraphEdgeRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Verify rebuilt scope manifests before deleting unsupported legacy assertions."""
        ...

    async def delete_version(
        self,
        document_version_id: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the records one document version owns."""
        ...

    async def delete_source_item(
        self,
        source_item_node_key: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete one source item, its versions and the links that touch it."""
        ...

    async def delete_source_scope(
        self,
        source_scope_id: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete a source scope's records and leave shared external stubs for pruning."""
        ...

    async def verify_schema_v2_migration(
        self,
        *,
        evidence_chunk_ids: Sequence[str],
        active_source_item_node_keys: Sequence[str],
        context: StorageOperationContext,
    ) -> GraphSchemaMigrationVerification:
        """Check that every active chunk and source item exists in the schema-v2 graph."""
        ...

    async def delete_legacy_tenant_projection(
        self,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the tenant's records written before graph schema v2."""
        ...

    async def tenant_projection_counts(
        self,
        *,
        context: StorageOperationContext,
    ) -> tuple[int, int]:
        """Return how many nodes and relations the tenant's projection holds."""
        ...

    async def delete_tenant_projection(
        self,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the tenant's whole projection."""
        ...
