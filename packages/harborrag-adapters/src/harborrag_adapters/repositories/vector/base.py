"""Base class of the vector repositories behind ``VectorRepositoryPort``.

Four reads are scoped: ``search``, ``sparse_search``, ``hybrid_search`` and
``distinct_values`` take the caller's ``access``, and an adapter refuses a missing one
before any I/O. Reads by ID, scans and counts carry no access filter, so a read path passes
their results through ``final_check``.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Sequence

from harborrag_adapters.repositories.lifecycle import RepositoryLifecycle
from harborrag_core.indexing import (
    HybridSearchQuery,
    SparseSearchQuery,
    VectorAccess,
    VectorFilter,
    VectorIndexRecord,
    VectorIndexScanPage,
    VectorIndexSpec,
    VectorSearchQuery,
    VectorSearchResult,
    VectorStoreCapabilities,
)
from harborrag_core.storage import StorageOperationContext


class HarborVectorRepository(RepositoryLifecycle):
    """Provider-independent vector persistence and retrieval."""

    @property
    @abstractmethod
    def capabilities(self) -> VectorStoreCapabilities:
        """Return features supported by the selected vector backend."""

    @abstractmethod
    async def ensure_index(
        self,
        spec: VectorIndexSpec,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Create or validate a collection through an idempotent operation."""

    @abstractmethod
    async def index_exists(
        self,
        name: str,
        *,
        context: StorageOperationContext,
    ) -> bool:
        """Return whether a tenant-scoped collection exists."""

    @abstractmethod
    async def delete_index(
        self,
        name: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete a tenant-scoped collection."""

    @abstractmethod
    async def upsert_records(
        self,
        index_name: str,
        records: Sequence[VectorIndexRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Insert or replace already-generated vector points."""

    @abstractmethod
    async def get_records(
        self,
        index_name: str,
        ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> list[VectorIndexRecord]:
        """Load vector points by stable HarborRAG identifiers."""

    @abstractmethod
    async def delete_records(
        self,
        index_name: str,
        ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete vector points by stable HarborRAG identifiers."""

    @abstractmethod
    async def scan_records(
        self,
        index_name: str,
        *,
        limit: int,
        cursor: str | None,
        filters: VectorFilter | None = None,
        context: StorageOperationContext,
    ) -> VectorIndexScanPage:
        """Scan vector points with a provider-independent cursor."""

    @abstractmethod
    async def distinct_values(  # noqa: PLR0913 - mirrors VectorRepositoryPort
        self,
        index_name: str,
        field: str,
        *,
        filters: VectorFilter | None = None,
        limit: int,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> tuple[str, ...]:
        """Return the distinct values of one indexed payload field among matching points.

        No point is loaded, so a caller that needs only which items match pays for no
        vectors or text.
        """

    @abstractmethod
    async def search(
        self,
        query: VectorSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Execute normalized dense similarity search."""

    @abstractmethod
    async def sparse_search(
        self,
        query: SparseSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Execute normalized sparse similarity search."""

    @abstractmethod
    async def hybrid_search(
        self,
        query: HybridSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Execute hybrid retrieval when the backend supports it."""
