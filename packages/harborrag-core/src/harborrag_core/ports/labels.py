"""Ports the label backfill uses to copy PostgreSQL's labels into Qdrant and the graph.

The backfill stamps labels in place and never re-embeds or changes an ID, a vector or a
version. Every method raises when its store fails (adapters translate vendor errors) and
never returns zero or an empty value to hide a failure.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from harborrag_core.indexing import VectorFilter
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.storage import StorageOperationContext


@dataclass(frozen=True, slots=True)
class SourceLabelCount:
    """Documents that carry one set of labels.

    Attributes:
        labels: The labels those documents carry.
        documents: Number of documents with these labels.
        source_scope_ids: Sorted, distinct ``documents.source_scope_id`` values.
    """

    labels: SourceLabels
    documents: int
    source_scope_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UnmappedConnection:
    """Documents with no labels because their connection has no ``sources`` row.

    Attributes:
        connection_id: The source key of the connection; never a document ID.
        documents: Number of documents with NULL labels under this connection.
    """

    connection_id: str
    documents: int


@dataclass(frozen=True, slots=True)
class LabelSummary:
    """What PostgreSQL holds for one tenant's labels.

    Attributes:
        tenant_id: The tenant summarised.
        sources: One entry per labelled source, sorted by source ID.
        unmapped: Documents with NULL labels, by connection ID.
    """

    tenant_id: str
    sources: tuple[SourceLabelCount, ...]
    unmapped: tuple[UnmappedConnection, ...]


@dataclass(frozen=True, slots=True)
class LabelPage:
    """One page of a source's documents and everything stored under them.

    Attributes:
        document_ids: Ascending, at most ``limit``, all after the ``after`` cursor.
        version_ids: Every version of those documents.
        active_version_ids: The ACTIVE versions among them.
        build_ids: Topology builds of those documents (``topology_builds`` joined to
            ``topology_jobs``).
        expected_points: Sum of ``len(manifest.evidence_point_ids)`` over the ACTIVE versions.
    """

    document_ids: tuple[str, ...]
    version_ids: tuple[str, ...]
    active_version_ids: tuple[str, ...]
    build_ids: tuple[str, ...]
    expected_points: int

    @property
    def next_after(self) -> str | None:
        """The last document ID, to pass as ``after`` for the next page; None when empty."""
        return self.document_ids[-1] if self.document_ids else None


@runtime_checkable
class DocumentLabelReaderPort(Protocol):
    """PostgreSQL side of the backfill.

    Every method raises on a store failure and never returns an empty value for one.
    ``fill_missing`` is the port's only PostgreSQL write.
    """

    async def tenant_exists(self, tenant_id: str) -> bool:
        """Return whether the tenant has a ``tenants`` row.

        Args:
            tenant_id: Tenant to look up.

        Returns:
            True when the row exists; False for an unknown or mistyped tenant.
        """
        ...

    async def summary(self, tenant_id: str, *, source_ids: Collection[str] = ()) -> LabelSummary:
        """Count a tenant's labelled documents per source and its unmapped documents.

        Args:
            tenant_id: Tenant to summarise.
            source_ids: Restrict the labelled sources to these IDs; empty means all.

        Returns:
            The per-source counts and the unmapped connections.
        """
        ...

    async def page(
        self, tenant_id: str, source_id: str, *, after: str | None, limit: int
    ) -> LabelPage:
        """Read one page of a source's documents, in ascending document ID order.

        Args:
            tenant_id: Tenant that owns the source.
            source_id: ``sources.id`` whose documents are read.
            after: Document ID cursor; only later documents are returned. None starts over.
            limit: Maximum documents in the page.

        Returns:
            The page; its ``next_after`` is None when no document remains.
        """
        ...

    async def fill_missing(self, tenant_id: str, *, limit: int) -> int:
        """Label up to ``limit`` documents whose labels are NULL.

        Only documents that join ``sources`` on ``(tenant_id, source_key)`` equal to
        ``(tenant_id, connection_id)`` are labelled, which is migration 0054's join.
        Safe to call again.

        Args:
            tenant_id: Tenant whose documents are labelled.
            limit: Maximum documents labelled by this call.

        Returns:
            Documents labelled; 0 when none is left to label.
        """
        ...


@runtime_checkable
class VectorPayloadMaintenancePort(Protocol):
    """Payload-only maintenance of a vector index.

    Every method raises on a store failure and never returns zero to hide one. Vectors and
    point IDs are never touched. Neither method creates an index.
    """

    async def count_records(
        self, index_name: str, filters: VectorFilter, *, context: StorageOperationContext
    ) -> int:
        """Count the points that match the filter.

        Args:
            index_name: Logical vector index.
            filters: Payload conditions the points must match.
            context: Storage context that scopes the call to its tenant.

        Returns:
            The number of matching points.

        Raises:
            StorageNotFoundError: The tenant has no such index.
        """
        ...

    async def set_payload(
        self,
        index_name: str,
        filters: VectorFilter,
        payload: Mapping[str, str],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Merge payload keys into every matching point, never overwriting the rest.

        Args:
            index_name: Logical vector index.
            filters: Payload conditions the points must match.
            payload: Keys and values to set.
            context: Storage context that scopes the call to its tenant.

        Raises:
            StorageNotFoundError: The tenant has no such index.
        """
        ...


@dataclass(frozen=True, slots=True)
class GraphLabelSelection:
    """Which graph records the backfill stamps.

    Knowledge nodes and relations with ``ownership_scope <> 'TENANT'`` and
    ``coalesce(placeholder, false) = false`` are selected when their
    ``document_version_id`` is in ``version_ids``, or when they have no ``document_id`` and
    their ``source_scope_id`` is in ``source_scope_ids``. TopologyRecord nodes, and the edges whose ``build_id`` matches, are
    selected when their ``build_id`` is in ``build_ids``. These records get all three labels.
    TENANT-owned records and placeholders are never selected; the tenant-record methods of
    ``GraphLabelPort`` cover them.

    Attributes:
        version_ids: Document versions whose knowledge records are selected.
        build_ids: Topology builds whose records are selected.
        source_scope_ids: Source scopes whose document-less knowledge records are selected.
    """

    version_ids: tuple[str, ...] = ()
    build_ids: tuple[str, ...] = ()
    source_scope_ids: tuple[str, ...] = ()


NO_GRAPH_RECORDS = GraphLabelSelection()
"""The selection that names no graph record."""


@runtime_checkable
class GraphLabelPort(Protocol):
    """Label maintenance of the graph store.

    Every method raises on a store failure and never returns zero to hide one. A record is
    mislabelled when any label key it must carry is missing or differs: all three for the
    records rule GL labels fully, the tenant key alone for TENANT-owned records and
    placeholders. A knowledge record with no ``ownership_scope`` that is not a placeholder,
    written before graph schema v2, is in neither group: it is never counted or stamped.
    Label reads run under the store's configured operation timeout, which a large tenant
    raises. A read for a tenant whose graph was never written raises
    ``StorageNotFoundError`` and creates no graph.

    Every method may also raise the store's own error, untranslated, when the store
    rejects a statement as malformed. That is a defect of the adapter, never a state of the
    store, so callers report it as an internal error.
    """

    async def count_mislabelled(
        self,
        labels: SourceLabels,
        selection: GraphLabelSelection,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Count the selected records that do not carry ``labels``.

        Args:
            labels: The labels the selected records must carry.
            selection: Which records to check.
            context: Storage context that scopes the call to its tenant.

        Returns:
            The number of mislabelled selected records.

        Raises:
            SourceLabelsInvalidError: ``labels`` name another tenant than ``context``.
                Nothing is counted.
            StorageNotFoundError: The tenant's graph was never written.
            Exception: The store's own error for a statement it rejects as malformed.
        """
        ...

    async def stamp(
        self,
        labels: SourceLabels,
        selection: GraphLabelSelection,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Set the three label keys on the mislabelled selected records only.

        Args:
            labels: The labels to set.
            selection: Which records to stamp.
            context: Storage context that scopes the call to its tenant.

        Returns:
            Records changed. A second call with the same arguments returns 0.

        Raises:
            SourceLabelsInvalidError: ``labels`` name another tenant than ``context``.
                Nothing is stamped.
            Exception: The store's own error for a statement it rejects as malformed.
        """
        ...

    async def count_unlabelled(
        self,
        *,
        known_source_ids: Collection[str],
        reported: GraphLabelSelection = NO_GRAPH_RECORDS,
        context: StorageOperationContext,
    ) -> int:
        """Count the records without a known source label that no other count reported.

        Counts records rule GL requires to be labelled whose ``harbor_source_id`` is missing
        or not in ``known_source_ids``. Every TopologyRecord node and topology edge counts.
        Placeholders and TENANT-owned knowledge records need no source label and are never
        counted; ``count_tenant_records_mislabelled`` reports theirs.

        A record ``reported`` selects is left out. A record whose document version, build
        or source scope is missing or not selected is counted. So is an edge from one build
        into another, even when both are selected: ``reported`` is merged, and no single
        selection may have held the edge. An unsure case is reported twice and never lost.

        Args:
            known_source_ids: Source IDs that exist in PostgreSQL.
            reported: The selections whose ``count_mislabelled`` was above zero in the same
                run, merged. Never pass one that counted zero or was not counted: its
                records would then be reported nowhere.
            context: Storage context that scopes the call to its tenant.

        Returns:
            The number of unlabelled records outside ``reported``.

        Raises:
            StorageNotFoundError: The tenant's graph was never written.
            Exception: The store's own error for a statement it rejects as malformed.
        """
        ...

    async def count_tenant_records_mislabelled(self, *, context: StorageOperationContext) -> int:
        """Count the tenant's TENANT-owned and placeholder records lacking the tenant label.

        A record lacks it when ``harbor_tenant_id`` is missing or names another tenant.

        Args:
            context: Storage context of the tenant; its tenant is the label they must carry.

        Returns:
            The number of such records.

        Raises:
            StorageNotFoundError: The tenant's graph was never written.
            Exception: The store's own error for a statement it rejects as malformed.
        """
        ...

    async def stamp_tenant_records(self, *, context: StorageOperationContext) -> int:
        """Set the tenant label alone on the tenant's records that lack it.

        Only TENANT-owned records and placeholders are changed, and only their
        ``harbor_tenant_id``: never a project or source label.

        Args:
            context: Storage context of the tenant; its tenant is the label set.

        Returns:
            Records changed. A second call returns 0.

        Raises:
            Exception: The store's own error for a statement it rejects as malformed.
        """
        ...
