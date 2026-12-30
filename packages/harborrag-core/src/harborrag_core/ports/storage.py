"""Structural storage boundaries shared by composition and application services.

Four vector reads are scoped: ``search``, ``sparse_search``, ``hybrid_search`` and
``distinct_values`` take the caller's ``access`` and refuse a missing one before any I/O.
Reads by ID, scans and counts carry no access filter, so a read path passes their results
through ``final_check``.
"""

from collections.abc import AsyncIterator
from typing import Protocol

from harborrag_core.indexing import (
    HybridSearchQuery,
    SparseSearchQuery,
    VectorAccess,
    VectorFilter,
    VectorSearchQuery,
    VectorSearchResult,
    VectorStoreCapabilities,
)
from harborrag_core.schemas.object_store import (
    ObjectMetadata,
    ObjectReference,
    ObjectStoreCapabilities,
    PutObjectRequest,
)
from harborrag_core.storage import RepositoryHealth, StorageOperationContext

from .indexing import VectorIndexRepositoryPort


class StorageLifecyclePort(Protocol):
    """A store that is connected before use and closed after."""

    async def connect(self) -> None:
        """Open the connection to the store."""
        ...

    async def close(self) -> None:
        """Close the connection to the store."""
        ...

    async def health(self) -> RepositoryHealth:
        """Report whether the store answers."""
        ...


class VectorRepositoryPort(VectorIndexRepositoryPort, StorageLifecyclePort, Protocol):
    """Tenant-scoped vector indexes, searched only within the caller's access.

    Each of the four scoped reads, ``search``, ``sparse_search``, ``hybrid_search`` and
    ``distinct_values``, raises ``HarborAccessFilterRequiredError`` before any I/O when
    ``access`` is missing, reaches nothing, names another tenant, or is a system read of
    another index. The inherited ``get_records`` and ``scan_records`` carry no access
    filter, so a read path passes their results through ``final_check``.
    """

    @property
    def capabilities(self) -> VectorStoreCapabilities:
        """What the backend supports."""
        ...

    async def index_exists(self, name: str, *, context: StorageOperationContext) -> bool:
        """Return whether the tenant has the index ``name``."""
        ...

    async def delete_index(self, name: str, *, context: StorageOperationContext) -> None:
        """Delete the tenant's index ``name``."""
        ...

    async def search(
        self,
        query: VectorSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Return the points nearest the dense query vector, within ``access``."""
        ...

    async def sparse_search(
        self,
        query: SparseSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Return the points that best match the sparse query vector, within ``access``."""
        ...

    async def hybrid_search(
        self,
        query: HybridSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Return the dense and sparse matches fused into one ranking, within ``access``."""
        ...

    async def distinct_values(  # noqa: PLR0913 - one keyword per part of the read
        self,
        index_name: str,
        field: str,
        *,
        filters: VectorFilter | None = None,
        limit: int,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> tuple[str, ...]:
        """Return the distinct values of one indexed payload field among matching points."""
        ...


class ObjectStorePort(StorageLifecyclePort, Protocol):
    """Buckets of immutable objects, addressed by bucket and key."""

    @property
    def capabilities(self) -> ObjectStoreCapabilities:
        """What the backend supports."""
        ...

    async def ensure_buckets(self, buckets: tuple[str, ...]) -> None:
        """Provision logical namespaces; implicit-namespace backends may do nothing."""
        ...

    async def validate_buckets(self, buckets: tuple[str, ...]) -> None:
        """Check read prerequisites without provisioning storage."""
        ...

    async def put(
        self, request: PutObjectRequest, *, context: StorageOperationContext
    ) -> ObjectReference:
        """Store one object and return its reference."""
        ...

    async def get_bytes(
        self,
        bucket: str,
        key: str,
        *,
        byte_range: tuple[int, int] | None,
        context: StorageOperationContext,
    ) -> bytes:
        """Return an object's bytes, or the ``byte_range`` of them."""
        ...

    def iter_bytes(
        self,
        bucket: str,
        key: str,
        *,
        chunk_size: int,
        context: StorageOperationContext,
    ) -> AsyncIterator[bytes]:
        """Stream an object's bytes in pieces of at most ``chunk_size``."""
        ...

    async def head(
        self, bucket: str, key: str, *, context: StorageOperationContext
    ) -> ObjectMetadata:
        """Return an object's metadata without its bytes."""
        ...

    async def exists(self, bucket: str, key: str, *, context: StorageOperationContext) -> bool:
        """Return whether the object exists."""
        ...

    async def delete(self, bucket: str, key: str, *, context: StorageOperationContext) -> bool:
        """Delete the object and return whether it existed."""
        ...

    async def list(
        self, bucket: str, prefix: str, *, limit: int, context: StorageOperationContext
    ) -> list[ObjectMetadata]:
        """Return the metadata of up to ``limit`` objects whose key starts with ``prefix``."""
        ...

    async def presign_download(
        self, bucket: str, key: str, *, expires_seconds: int, context: StorageOperationContext
    ) -> str:
        """Return a download URL that expires after ``expires_seconds``."""
        ...
