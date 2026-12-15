"""Create and validate the tenant-scoped Qdrant collections and their payload indexes.

The tenant index of a spec is created with ``is_tenant`` and rebuilt when an existing
index lacks it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from harborrag_adapters.repositories.errors import HarborStorageValidationError
from harborrag_adapters.repositories.telemetry import traced_repository_operation
from harborrag_adapters.repositories.vector.qdrant.client import QdrantDBClient
from harborrag_adapters.repositories.vector.qdrant.errors import translate_qdrant_errors
from harborrag_adapters.repositories.vector.qdrant.mapping import QdrantMapper
from harborrag_adapters.repositories.vector.qdrant.query import QdrantQueryExecutor
from harborrag_core.indexing import VectorIndexSpec
from harborrag_core.storage import StorageOperationContext

try:
    from qdrant_client import models as qm
except ImportError:  # pragma: no cover - optional dependency
    qm = None  # type: ignore[assignment]

# Named by field rather than resolved from the value, because a payload index is
# created against an empty collection: there is no value to infer a type from.
_INTEGER_PAYLOAD_FIELDS = frozenset({"token_count"})
_FLOAT_PAYLOAD_FIELDS = frozenset({"quality_score"})


def _is_tenant(existing: object) -> bool:
    """Return whether a stored payload index is marked ``is_tenant``."""
    params = (
        existing.get("params")
        if isinstance(existing, Mapping)
        else getattr(existing, "params", None)
    )
    flag = (
        params.get("is_tenant")
        if isinstance(params, Mapping)
        else getattr(params, "is_tenant", None)
    )
    return flag is True


class QdrantCollectionMixin:
    """Create and validate tenant-scoped Qdrant collections."""

    _database: QdrantDBClient
    _queries: QdrantQueryExecutor
    _specs: dict[tuple[str, str], VectorIndexSpec]
    _collection_locks: dict[tuple[str, str], asyncio.Lock]

    @traced_repository_operation("ensure_index")
    @translate_qdrant_errors
    async def ensure_index(
        self,
        spec: VectorIndexSpec,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Create the tenant's collection, or add and rebuild the payload indexes it lacks."""
        if not spec.tenant_scoped:
            raise HarborStorageValidationError(
                "the Qdrant adapter requires tenant_scoped=True",
                context=self._queries.error_context(
                    "ensure_index", spec.index_name, context=context
                ),
            )
        key = self._queries.spec_key(spec.index_name, context)
        lock = self._collection_locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._ensure_collection(spec, context=context)

    async def _ensure_collection(
        self,
        spec: VectorIndexSpec,
        *,
        context: StorageOperationContext,
    ) -> None:
        name = self._queries.collection_name(spec.index_name, context)
        client = self._database.raw
        if not await client.collection_exists(name):
            try:
                await client.create_collection(**self._collection_options(name, spec))
            except Exception:
                if not await client.collection_exists(name):
                    raise
            else:
                for field in spec.metadata_indexes:
                    await client.create_payload_index(
                        collection_name=name,
                        field_name=field,
                        field_schema=self._payload_schema(field, spec),
                        wait=True,
                    )
                self._specs[self._queries.spec_key(spec.index_name, context)] = spec
                return
        await self._validate_collection(name, spec, context)

    async def _validate_collection(
        self,
        name: str,
        spec: VectorIndexSpec,
        context: StorageOperationContext,
    ) -> None:
        persisted = await self._queries.require_spec(spec.index_name, context)
        persisted_shape = (
            persisted.dimension,
            persisted.distance,
            persisted.dense_vector_name,
            persisted.sparse_vector_name,
            persisted.sparse_idf,
        )
        requested_shape = (
            spec.dimension,
            spec.distance,
            spec.dense_vector_name,
            spec.sparse_vector_name,
            spec.sparse_idf,
        )
        if persisted_shape != requested_shape:
            error_context = self._queries.error_context("ensure_index", spec.index_name)
            # Both dimensions are plain integers, so callers may surface them to the
            # operator; they are the usual reason a re-configured run cannot start.
            error_context.metadata.update(
                existing_dimension=persisted.dimension,
                configured_dimension=spec.dimension,
            )
            raise HarborStorageValidationError(
                f"index {spec.index_name!r} already exists with another vector schema "
                f"(existing_dimension={persisted.dimension}, "
                f"configured_dimension={spec.dimension})",
                context=error_context,
            )
        info = await self._database.raw.get_collection(name)
        existing_indexes = getattr(info, "payload_schema", {}) or {}
        for field in spec.metadata_indexes:
            existing = existing_indexes.get(field)
            if existing is not None and self._payload_schema_matches(field, existing, spec):
                continue
            if existing is not None:
                await self._database.raw.delete_payload_index(
                    collection_name=name, field_name=field, wait=True
                )
            await self._database.raw.create_payload_index(
                collection_name=name,
                field_name=field,
                field_schema=self._payload_schema(field, spec),
                wait=True,
            )
        self._specs[self._queries.spec_key(spec.index_name, context)] = spec

    @staticmethod
    def _collection_options(
        physical_name: str,
        spec: VectorIndexSpec,
    ) -> dict[str, Any]:
        dense = qm.VectorParams(
            size=spec.dimension,
            distance=QdrantMapper.distance(spec.distance, qm),
        )
        options: dict[str, Any] = {"collection_name": physical_name}
        if spec.dense_vector_name is None:
            options["vectors_config"] = dense
            return options
        options["vectors_config"] = {spec.dense_vector_name: dense}
        if spec.sparse_vector_name is not None:
            options["sparse_vectors_config"] = {
                spec.sparse_vector_name: qm.SparseVectorParams(
                    modifier=qm.Modifier.IDF if spec.sparse_idf else None
                )
            }
        return options

    @staticmethod
    def _payload_schema(
        field: str, spec: VectorIndexSpec | None = None
    ) -> qm.PayloadSchemaType | qm.KeywordIndexParams:
        """Choose the index kind a payload field can actually be filtered with.

        A keyword index answers equality and set membership only. Giving one to a
        numeric field would leave every range filter on it doing a full scan while
        still reporting the field as indexed, so the numeric fields are named here
        even before anything asks to index them -- or, for a declared source field
        such as ``fields.years_of_experience``, named numeric by the spec. The spec's
        tenant index is a keyword index marked ``is_tenant``, so Qdrant stores each
        tenant's points together.
        """
        if spec is not None and field == spec.tenant_index:
            return qm.KeywordIndexParams(type=qm.KeywordIndexType.KEYWORD, is_tenant=True)
        if field in _INTEGER_PAYLOAD_FIELDS:
            return qm.PayloadSchemaType.INTEGER
        if field in _FLOAT_PAYLOAD_FIELDS or (
            spec is not None and field in spec.float_metadata_indexes
        ):
            return qm.PayloadSchemaType.FLOAT
        return qm.PayloadSchemaType.KEYWORD

    @classmethod
    def _payload_schema_matches(
        cls, field: str, existing: object, spec: VectorIndexSpec | None = None
    ) -> bool:
        current = (
            existing.get("data_type")
            if isinstance(existing, Mapping)
            else getattr(existing, "data_type", None)
        )
        if current is None:
            return True
        expected = cls._payload_schema(field, spec)
        expected_type = getattr(expected, "type", expected)
        if (
            str(getattr(current, "value", current)).lower()
            != str(getattr(expected_type, "value", expected_type)).lower()
        ):
            return False
        if spec is not None and field == spec.tenant_index:
            return _is_tenant(existing)
        return True

    @traced_repository_operation("index_exists")
    @translate_qdrant_errors
    async def index_exists(
        self,
        name: str,
        *,
        context: StorageOperationContext,
    ) -> bool:
        """Return whether the tenant's collection exists."""
        physical_name = self._queries.collection_name(name, context)
        return bool(await self._database.raw.collection_exists(physical_name))

    @traced_repository_operation("delete_index")
    @translate_qdrant_errors
    async def delete_index(
        self,
        name: str,
        *,
        context: StorageOperationContext,
    ) -> None:
        """Delete the tenant's collection; a missing one is not an error."""
        physical_name = self._queries.collection_name(name, context)
        if await self._database.raw.collection_exists(physical_name):
            await self._database.raw.delete_collection(collection_name=physical_name)
        self._specs.pop(self._queries.spec_key(name, context), None)
