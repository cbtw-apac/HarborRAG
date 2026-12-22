"""Tenant-scoped Qdrant reads, counts and payload merges over repository-owned schemas.

A search or facet builds its access filter first, so an unscoped read is refused before any
Qdrant call. Reads by ID, scans and counts carry no access filter: a caller that serves their
points to a reader passes each one through the access final check first. Every
operation then resolves the collection's spec, so a missing collection raises
``HarborStorageNotFoundError`` and never an empty answer.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping, Sequence
from typing import TYPE_CHECKING, Any

from harborrag_adapters.repositories.errors import (
    HarborStorageCapabilityError,
    HarborStorageNotFoundError,
    HarborStorageValidationError,
    HarborVectorDimensionError,
    StorageErrorContext,
)
from harborrag_adapters.repositories.vector.qdrant.access import access_filter
from harborrag_adapters.repositories.vector.qdrant.client import QdrantDBClient
from harborrag_adapters.repositories.vector.qdrant.config import QdrantVectorConfig
from harborrag_adapters.repositories.vector.qdrant.mapping import QdrantMapper, SdkValue
from harborrag_adapters.repositories.vector.qdrant.query_mapping import (
    dense_similarity,
    fused_results,
    point_record,
    search_result,
    sparse_result,
    vectors,
)
from harborrag_adapters.repositories.vector.qdrant.schema_mapping import (
    collection_spec_from_qdrant,
)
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
)
from harborrag_core.storage import StorageFamily, StorageOperationContext
from harborrag_core.storage.namespace import tenant_namespace

if TYPE_CHECKING:
    from qdrant_client.models import QueryResponse

_MAX_HYBRID_CANDIDATES = 1_000
"""Most candidates per lane fusion will hold in memory at once."""

qm: Any
try:
    from qdrant_client import models as _qm
except ImportError:  # pragma: no cover - optional dependency
    qm = None
else:
    qm = _qm


class QdrantQueryExecutor:
    """Tenant-scoped Qdrant reads against repository-owned schemas."""

    def __init__(
        self,
        *,
        client: QdrantDBClient,
        config: QdrantVectorConfig,
        specs: MutableMapping[tuple[str, str], VectorIndexSpec],
    ) -> None:
        if qm is None:
            raise ImportError("qdrant-client is not installed")
        self._client = client
        self._config = config
        self._specs = specs
        self._indexed: dict[tuple[str, str], frozenset[str]] = {}

    async def get(
        self,
        collection: str,
        ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> list[VectorIndexRecord]:
        """Read points by ID with their payloads and vectors, leaving absent IDs out.

        No access filter applies, so a caller that serves the points to a reader passes
        each one through the access final check before returning anything of it.
        """
        spec = await self.require_spec(collection, context)
        records = await self._client.raw.retrieve(
            collection_name=self.collection_name(collection, context),
            ids=[QdrantMapper.point_id(item) for item in ids],
            with_payload=True,
            with_vectors=True,
        )
        output: list[VectorIndexRecord] = []
        for record in records:
            payload = dict(record.payload or {})
            vector, sparse, named = vectors(record.vector, spec)
            output.append(
                VectorIndexRecord(
                    id=str(record.id),
                    tenant_id=context.tenant_id,
                    vector=vector,
                    sparse_vector=sparse,
                    named_vectors=named,
                    payload=payload,
                )
            )
        return output

    async def scan(
        self,
        collection: str,
        *,
        limit: int,
        cursor: str | None,
        filters: VectorFilter | None = None,
        context: StorageOperationContext,
    ) -> VectorIndexScanPage:
        """Read one page of points that match the optional filter."""
        spec = await self.require_spec(collection, context)
        records, next_offset = await self._client.raw.scroll(
            collection_name=self.collection_name(collection, context),
            scroll_filter=QdrantMapper.filter(filters, qm),
            limit=limit,
            offset=cursor,
            with_payload=True,
            with_vectors=True,
        )
        points = [point_record(record, context, spec) for record in records]
        return VectorIndexScanPage(
            records=points,
            next_cursor=str(next_offset) if next_offset is not None else None,
        )

    async def count(
        self,
        collection: str,
        filters: VectorFilter,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Count the matching points exactly, because the answer gates a backfill."""
        await self.require_spec(collection, context)
        response = await self._client.raw.count(
            collection_name=self.collection_name(collection, context),
            count_filter=QdrantMapper.filter(filters, qm),
            exact=True,
        )
        return int(response.count)

    async def set_payload(
        self,
        collection: str,
        filters: VectorFilter,
        payload: Mapping[str, str],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Merge ``payload`` into the points the filter selects and wait for the write."""
        await self.require_spec(collection, context)
        await self._client.raw.set_payload(
            collection_name=self.collection_name(collection, context),
            payload=dict(payload),
            points=QdrantMapper.filter(filters, qm),
            wait=True,
        )

    async def distinct_values(  # noqa: PLR0913 - mirrors VectorRepositoryPort
        self,
        collection: str,
        field: str,
        *,
        filters: VectorFilter | None = None,
        limit: int,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> tuple[str, ...]:
        """Return the distinct values of one keyword-indexed field within ``access``.

        The facet counts nothing and is exact. Its answer is used as a filter, and an
        approximate facet could drop a matching value with every point that value names.
        """
        facet_filter = access_filter(
            access, filters, index_name=collection, tenant_id=context.tenant_id, models=qm
        )
        await self.require_spec(collection, context)
        response = await self._client.raw.facet(
            collection_name=self.collection_name(collection, context),
            key=field,
            facet_filter=facet_filter,
            limit=limit,
            exact=True,
        )
        return tuple(str(hit.value) for hit in response.hits)

    async def indexed_payload_fields(
        self,
        collection: str,
        *,
        refresh: bool = False,
        context: StorageOperationContext,
    ) -> frozenset[str]:
        """Return the payload keys this collection indexes, as Qdrant reports them.

        The keys are cached per collection, because a caller asks on every filtered search.
        A caller that finds a key missing passes ``refresh`` once, so an index an operator
        added since is honoured without a restart.
        """
        key = self.spec_key(collection, context)
        if not refresh and key in self._indexed:
            return self._indexed[key]
        await self.require_spec(collection, context)
        info = await self._client.raw.get_collection(self.collection_name(collection, context))
        fields = frozenset(str(name) for name in getattr(info, "payload_schema", None) or {})
        self._indexed[key] = fields
        return fields

    async def search(
        self,
        query: VectorSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Run a dense similarity search within ``access``.

        Points come back with their payload, which authoritative candidate filtering reads.
        Qdrant compares a threshold with the metric's raw score, while HarborRAG reports
        normalized scores. A search with a threshold therefore pages through Qdrant's results
        until the normalized page is full, Qdrant runs out or a point misses the threshold,
        with no cap that could cut a deep page short. Points come best first and normalizing
        keeps that order, so nothing after the first miss can match. Every page carries the
        access filter.
        """
        query_filter = access_filter(
            access,
            query.filters,
            index_name=query.index_name,
            tenant_id=context.tenant_id,
            models=qm,
        )
        spec = await self.require_spec(query.index_name, context)
        self.assert_dimension(spec, query.vector)
        if query.score_threshold is None:
            response = await self._query_points(
                query,
                query_filter,
                context=context,
                limit=query.top_k,
                offset=query.offset,
            )
            return [search_result(point, query, spec) for point in response.points]

        output: list[VectorSearchResult] = []
        matching_seen = 0
        provider_offset = 0
        batch_size = max(100, query.top_k)
        while len(output) < query.top_k:
            response = await self._query_points(
                query,
                query_filter,
                context=context,
                limit=batch_size,
                offset=provider_offset,
            )
            points = list(response.points)
            if not points:
                break
            for point in points:
                result = search_result(point, query, spec)
                if result.score < query.score_threshold:
                    return output
                if matching_seen >= query.offset:
                    output.append(result)
                    if len(output) >= query.top_k:
                        break
                matching_seen += 1
            provider_offset += len(points)
            if len(points) < batch_size:
                break
        return output

    async def hybrid_search(
        self,
        query: HybridSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Run dense and sparse searches within ``access`` and fuse their results.

        Fusion holds both lanes in memory, so the candidates are capped at
        ``_MAX_HYBRID_CANDIDATES``. A page beyond the cap raises
        ``HarborStorageCapabilityError``. The empty slice it would otherwise return would
        read as no more results for a page that was never looked at.
        """
        query_filter = access_filter(
            access,
            query.filters,
            index_name=query.index_name,
            tenant_id=context.tenant_id,
            models=qm,
        )
        spec = await self.require_spec(query.index_name, context)
        self.assert_dimension(spec, query.vector)
        if spec.dense_vector_name is None or spec.sparse_vector_name is None:
            raise HarborStorageCapabilityError(
                f"collection schema {query.index_name!r} has no sparse vector lane",
                context=self.error_context("hybrid_search", query.index_name, context=context),
            )
        if query.offset + query.top_k > _MAX_HYBRID_CANDIDATES:
            raise HarborStorageCapabilityError(
                f"hybrid search cannot page beyond {_MAX_HYBRID_CANDIDATES} candidates; "
                f"requested offset {query.offset} with top_k {query.top_k}",
                context=self.error_context("hybrid_search", query.index_name, context=context),
            )
        candidate_limit = min(
            _MAX_HYBRID_CANDIDATES,
            max(query.top_k + query.offset, query.top_k * 4),
        )
        common = {
            "collection_name": self.collection_name(query.index_name, context),
            "query_filter": query_filter,
            "limit": candidate_limit,
            "with_payload": True,
            "with_vectors": query.include_vectors,
        }
        dense_response = await self._client.raw.query_points(
            query=query.vector,
            using=spec.dense_vector_name,
            **common,
        )
        sparse_response = await self._client.raw.query_points(
            query=qm.SparseVector(
                indices=query.sparse_vector.indices,
                values=query.sparse_vector.values,
            ),
            using=spec.sparse_vector_name,
            **common,
        )
        output = fused_results(
            dense_response.points,
            sparse_response.points,
            query=query,
            spec=spec,
        )
        page = output[query.offset : query.offset + query.top_k]
        dense_ids = {str(point.id) for point in dense_response.points}
        unmeasured = [result.id for result in page if result.id not in dense_ids]
        if not unmeasured:
            return page
        measured = await self._dense_similarity(
            query, spec, unmeasured, query_filter, context=context
        )
        return [
            result.model_copy(update={"relevance": measured[result.id]})
            if result.id in measured
            else result
            for result in page
        ]

    async def _dense_similarity(
        self,
        query: HybridSearchQuery,
        spec: VectorIndexSpec,
        ids: Sequence[str],
        query_filter: SdkValue | None,
        *,
        context: StorageOperationContext,
    ) -> dict[str, float | None]:
        """Measure the dense similarity of hits only the sparse lane found.

        Without it a keyword-only hit has no honest relevance at all, and a
        threshold either drops it blindly or passes it blindly. Scoring a handful
        of known ids is an exact comparison over those points alone -- no graph
        walk, no payload scan -- so it costs a few vector reads, not a search.
        The search's access filter applies here too, so this read stays in scope.
        """
        scoped = [query_filter] if query_filter is not None else []
        response = await self._client.raw.query_points(
            collection_name=self.collection_name(query.index_name, context),
            query=query.vector,
            using=spec.dense_vector_name,
            query_filter=qm.Filter(must=[qm.HasIdCondition(has_id=list(ids)), *scoped]),
            limit=len(ids),
            with_payload=False,
            with_vectors=False,
        )
        return {
            str(point.id): dense_similarity(float(point.score), spec.distance)
            for point in response.points
        }

    async def sparse_search(
        self,
        query: SparseSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Run a sparse-vector search within ``access``."""
        query_filter = access_filter(
            access,
            query.filters,
            index_name=query.index_name,
            tenant_id=context.tenant_id,
            models=qm,
        )
        spec = await self.require_spec(query.index_name, context)
        if spec.sparse_vector_name is None:
            raise HarborStorageCapabilityError(
                f"collection schema {query.index_name!r} has no sparse vector lane",
                context=self.error_context("sparse_search", query.index_name, context=context),
            )
        response = await self._client.raw.query_points(
            collection_name=self.collection_name(query.index_name, context),
            query=qm.SparseVector(
                indices=query.sparse_vector.indices,
                values=query.sparse_vector.values,
            ),
            using=spec.sparse_vector_name,
            query_filter=query_filter,
            limit=query.top_k,
            offset=query.offset,
            with_payload=True,
            with_vectors=query.include_vectors,
        )
        output = [sparse_result(point, query=query, spec=spec) for point in response.points]
        if query.score_threshold is None:
            return output
        return [result for result in output if result.score >= query.score_threshold]

    async def require_spec(
        self,
        collection: str,
        context: StorageOperationContext,
    ) -> VectorIndexSpec:
        """Return the collection's spec, reading it from Qdrant once.

        Args:
            collection: Logical index name.
            context: Storage context that scopes the call to its tenant.

        Returns:
            The collection's spec.

        Raises:
            HarborStorageNotFoundError: The tenant has no such collection.
        """
        key = self.spec_key(collection, context)
        try:
            return self._specs[key]
        except KeyError:
            physical_name = self.collection_name(collection, context)
            if not await self._client.raw.collection_exists(physical_name):
                raise HarborStorageNotFoundError(
                    f"collection schema {collection!r} does not exist",
                    context=self.error_context("schema_lookup", collection),
                ) from None
            info = await self._client.raw.get_collection(physical_name)
            spec = collection_spec_from_qdrant(
                info,
                collection=collection,
                error_context=self.error_context("schema_lookup", collection),
                models=qm,
            )
            self._specs[key] = spec
            return spec

    async def _query_points(
        self,
        query: VectorSearchQuery,
        query_filter: SdkValue | None,
        *,
        context: StorageOperationContext,
        limit: int,
        offset: int,
    ) -> QueryResponse:
        """Read one page of a dense search under the search's access filter."""
        spec = await self.require_spec(query.index_name, context)
        response: QueryResponse = await self._client.raw.query_points(
            collection_name=self.collection_name(query.index_name, context),
            query=query.vector,
            using=spec.dense_vector_name,
            query_filter=query_filter,
            limit=limit,
            offset=offset,
            with_payload=True,
            with_vectors=query.include_vectors,
        )
        return response

    def assert_dimension(self, spec: VectorIndexSpec, vector: Sequence[float]) -> None:
        """Reject a dense vector whose length differs from the collection's dimension."""
        if len(vector) != spec.dimension:
            raise HarborVectorDimensionError(
                f"vector dimension {len(vector)} does not match {spec.dimension}",
                context=self.error_context("validate_dimension", spec.index_name),
            )

    def collection_name(
        self,
        collection: str,
        context: StorageOperationContext,
    ) -> str:
        """Return the physical collection name of a tenant's logical index."""
        tenant = str(context.tenant_id)
        for label, value in (("tenant", tenant), ("index", collection)):
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value) is None:
                raise HarborStorageValidationError(
                    f"Qdrant {label} name must use 1-128 ASCII letters, digits, '.', '_' or '-'",
                    context=self.error_context(
                        "collection_name",
                        collection,
                        context=context,
                    ),
                )
        return f"{tenant_namespace(tenant, self._config.namespace_prefix)}_{collection}"

    def spec_key(
        self,
        collection: str,
        context: StorageOperationContext,
    ) -> tuple[str, str]:
        """Return the key under which a tenant's index spec is cached."""
        return str(context.tenant_id), collection

    def error_context(
        self,
        operation: str,
        resource_name: str | None = None,
        *,
        context: StorageOperationContext | None = None,
    ) -> StorageErrorContext:
        """Build the context a storage error carries: IDs and names, never content."""
        return StorageErrorContext(
            family=StorageFamily.VECTOR,
            backend="qdrant",
            instance_name=self._config.instance_name,
            operation=operation,
            tenant_id=str(context.tenant_id) if context is not None else None,
            resource_name=resource_name,
        )
