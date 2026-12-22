"""Qdrant implementation of the tenant-scoped vector repository.

Each tenant has its own collection. Nothing outside the Qdrant adapter package imports
``qdrant_client``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

from harborrag_adapters.repositories.errors import (
    HarborStorageCapabilityError,
    MissingOptionalDependencyError,
)
from harborrag_adapters.repositories.policies.tenancy import ensure_tenant
from harborrag_adapters.repositories.telemetry import (
    RepositoryTelemetry,
    StorageTelemetryHook,
    traced_repository_operation,
)
from harborrag_adapters.repositories.vector.base import HarborVectorRepository
from harborrag_adapters.repositories.vector.qdrant.client import QdrantDBClient
from harborrag_adapters.repositories.vector.qdrant.collections import (
    QdrantCollectionMixin,
)
from harborrag_adapters.repositories.vector.qdrant.config import QdrantVectorConfig
from harborrag_adapters.repositories.vector.qdrant.errors import translate_qdrant_errors
from harborrag_adapters.repositories.vector.qdrant.health import qdrant_health
from harborrag_adapters.repositories.vector.qdrant.mapping import QdrantMapper
from harborrag_adapters.repositories.vector.qdrant.query import QdrantQueryExecutor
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
from harborrag_core.storage import (
    RepositoryHealth,
    StorageFamily,
    StorageOperationContext,
)

qm: Any
try:
    from qdrant_client import models as _qm
except ImportError:  # pragma: no cover - optional dependency
    qm = None
else:
    qm = _qm

_UPSERT_BATCH_POINTS = 128


class QdrantVectorRepository(QdrantCollectionMixin, HarborVectorRepository):
    """Tenant-scoped dense and sparse vectors stored and searched through Qdrant."""

    def __init__(
        self,
        config: QdrantVectorConfig,
        telemetry: StorageTelemetryHook | None = None,
        *,
        client: QdrantDBClient | None = None,
    ) -> None:
        if qm is None:
            raise MissingOptionalDependencyError("qdrant-client")
        self._config = config
        self._telemetry = RepositoryTelemetry(
            telemetry,
            family=StorageFamily.VECTOR,
            backend="qdrant",
        )
        self._database = client or QdrantDBClient(
            deployment=config.deployment,
            url=config.url,
            path=config.path,
            api_key=config.api_key.get_secret_value() if config.api_key else None,
            prefer_grpc=config.prefer_grpc,
            operation_timeout_seconds=config.operation_timeout_seconds,
            grpc_port=config.grpc_port,
        )
        self._specs: dict[tuple[str, str], VectorIndexSpec] = {}
        self._collection_locks = {}
        self._queries = QdrantQueryExecutor(
            client=self._database,
            config=config,
            specs=self._specs,
        )

    @property
    def capabilities(self) -> VectorStoreCapabilities:
        """What Qdrant supports: dense, sparse and named vectors, filters and pagination."""
        return VectorStoreCapabilities(
            supports_dense_vectors=True,
            supports_sparse_vectors=True,
            supports_named_vectors=True,
            supports_hybrid_search=True,
            supports_metadata_filtering=True,
            supports_delete_by_filter=True,
            supports_index_aliases=False,
            supports_quantization=False,
            supports_pagination=True,
        )

    @translate_qdrant_errors
    async def connect(self) -> None:
        """Open the Qdrant client and check that the server answers.

        A refused or unreachable server raises ``HarborStorageConnectionError``, and one
        that does not answer within the operation timeout ``HarborStorageTimeoutError``.
        """
        await self._database.connect()

    async def close(self) -> None:
        """Close the Qdrant client."""
        await self._database.close()

    async def health(self) -> RepositoryHealth:
        """Report whether Qdrant answers."""
        return await qdrant_health(self._database, self._config)

    @traced_repository_operation("upsert_records")
    @translate_qdrant_errors
    async def upsert_records(
        self,
        index_name: str,
        records: Sequence[VectorIndexRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Upsert in requests of at most 128 points, below Qdrant's 32 MiB request limit.

        A failure can leave earlier requests written; upserts are idempotent, so a retry
        completes the set.
        """
        spec = await self._queries.require_spec(index_name, context)
        qdrant_points = []
        for point in records:
            ensure_tenant(
                point.tenant_id,
                context,
                error_context=self._queries.error_context(
                    "upsert_records", index_name, context=context
                ),
            )
            self._queries.assert_dimension(spec, point.vector)
            vector: (
                list[float]
                | dict[
                    str,
                    list[float] | qm.SparseVector,
                ]
            ) = point.vector
            if spec.dense_vector_name is not None:
                reserved = {
                    spec.dense_vector_name,
                    spec.sparse_vector_name,
                }
                if any(name in reserved for name in point.named_vectors):
                    raise HarborStorageCapabilityError(
                        "point named vectors must not replace collection-owned lanes",
                        context=self._queries.error_context(
                            "upsert_records", index_name, context=context
                        ),
                    )
                vector = {
                    spec.dense_vector_name: point.vector,
                    **point.named_vectors,
                }
                if spec.sparse_vector_name is not None:
                    if point.sparse_vector is None:
                        raise HarborStorageCapabilityError(
                            "the collection requires a sparse vector for every point",
                            context=self._queries.error_context(
                                "upsert_records", index_name, context=context
                            ),
                        )
                    vector[spec.sparse_vector_name] = qm.SparseVector(
                        indices=point.sparse_vector.indices,
                        values=point.sparse_vector.values,
                    )
            qdrant_points.append(
                QdrantMapper.point(
                    point,
                    cast("qm.VectorStruct", vector),  # a list or named lanes, both Qdrant shapes
                    qm,
                )
            )
        collection_name = self._queries.collection_name(index_name, context)
        for start in range(0, len(qdrant_points), _UPSERT_BATCH_POINTS):
            await self._database.raw.upsert(
                collection_name=collection_name,
                points=qdrant_points[start : start + _UPSERT_BATCH_POINTS],
                wait=True,
            )

    @traced_repository_operation("get_records")
    @translate_qdrant_errors
    async def get_records(
        self,
        index_name: str,
        ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> list[VectorIndexRecord]:
        """Read points by ID with their payloads and vectors."""
        return await self._queries.get(index_name, ids, context=context)

    @traced_repository_operation("delete_records")
    @translate_qdrant_errors
    async def delete_records(
        self,
        index_name: str,
        ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete points by ID.

        The index's spec is resolved first, as every other operation does, so an unknown
        index raises ``HarborStorageNotFoundError`` instead of Qdrant's own 404 crossing the
        port.
        """
        await self._queries.require_spec(index_name, context)
        await self._database.raw.delete(
            collection_name=self._queries.collection_name(index_name, context),
            points_selector=qm.FilterSelector(
                filter=qm.Filter(
                    must=[
                        qm.HasIdCondition(has_id=[QdrantMapper.point_id(item) for item in ids]),
                    ]
                )
            ),
            wait=True,
        )

    @traced_repository_operation("scan_records")
    @translate_qdrant_errors
    async def scan_records(
        self,
        index_name: str,
        *,
        limit: int,
        cursor: str | None,
        filters: VectorFilter | None = None,
        context: StorageOperationContext,
    ) -> VectorIndexScanPage:
        """Read one page of points that match the optional filter."""
        return await self._queries.scan(
            index_name,
            limit=limit,
            cursor=cursor,
            filters=filters,
            context=context,
        )

    @traced_repository_operation("distinct_values")
    @translate_qdrant_errors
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
        """List the distinct values of one keyword-indexed payload field within ``access``."""
        return await self._queries.distinct_values(
            index_name, field, filters=filters, limit=limit, access=access, context=context
        )

    @traced_repository_operation("count_records")
    @translate_qdrant_errors
    async def count_records(
        self,
        index_name: str,
        filters: VectorFilter,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Count the points that match the filter, exactly.

        Args:
            index_name: Logical vector index.
            filters: Payload conditions the points must match.
            context: Storage context that scopes the call to its tenant.

        Returns:
            The number of matching points.

        Raises:
            HarborStorageNotFoundError: The tenant has no such collection.
        """
        return await self._queries.count(index_name, filters, context=context)

    @traced_repository_operation("set_payload")
    @translate_qdrant_errors
    async def set_payload(
        self,
        index_name: str,
        filters: VectorFilter,
        payload: Mapping[str, str],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Merge payload keys into every matching point and leave the other keys alone.

        Vectors and point IDs are untouched. Safe to repeat.

        Args:
            index_name: Logical vector index.
            filters: Payload conditions the points must match.
            payload: Keys and values to set.
            context: Storage context that scopes the call to its tenant.

        Raises:
            HarborStorageNotFoundError: The tenant has no such collection.
        """
        await self._queries.set_payload(index_name, filters, payload, context=context)

    @traced_repository_operation("indexed_payload_fields")
    @translate_qdrant_errors
    async def indexed_payload_fields(
        self,
        index_name: str,
        *,
        refresh: bool = False,
        context: StorageOperationContext,
    ) -> frozenset[str]:
        """Return the indexed payload keys, so a caller can refuse an unindexed filter."""
        return await self._queries.indexed_payload_fields(
            index_name, refresh=refresh, context=context
        )

    @traced_repository_operation("search")
    @translate_qdrant_errors
    async def search(
        self,
        query: VectorSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Run a dense similarity search within ``access``."""
        return await self._queries.search(query, access=access, context=context)

    @traced_repository_operation("sparse_search")
    @translate_qdrant_errors
    async def sparse_search(
        self,
        query: SparseSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Run a sparse-vector search within ``access``."""
        return await self._queries.sparse_search(query, access=access, context=context)

    @traced_repository_operation("hybrid_search")
    @translate_qdrant_errors
    async def hybrid_search(
        self,
        query: HybridSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Run dense and sparse searches within ``access`` and fuse their results."""
        return await self._queries.hybrid_search(query, access=access, context=context)
