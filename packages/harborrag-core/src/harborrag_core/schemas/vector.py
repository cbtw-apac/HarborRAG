"""Backend-independent vector index, record and search schemas.

Adapters translate these into their backend's types. Nothing here names a backend.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Any

from pydantic import Field, field_validator, model_validator

from harborrag_core.base import StrictModel
from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.context import AccessScope, ScopeCoverage

SYSTEM_READ_INDEXES: frozenset[str] = frozenset({"memories"})
VECTOR_ACCESS_REQUIRED_MESSAGE = "vector search requires the caller's access scope"


def _validate_dense_vector(value: list[float], *, label: str = "") -> list[float]:
    """Reject an empty dense vector or one holding a value that is not finite."""
    prefix = f"{label} " if label else ""
    if not value:
        raise ValueError(f"{prefix}vector must not be empty")
    if not all(isfinite(item) for item in value):
        raise ValueError(f"{prefix}vector values must be finite")
    return value


class VectorDistance(StrEnum):
    """Enumerates supported vector distance values."""

    COSINE = "cosine"
    DOT_PRODUCT = "dot_product"
    EUCLIDEAN = "euclidean"
    MANHATTAN = "manhattan"


class FilterOperator(StrEnum):
    """Enumerates supported filter operator values."""

    EQUALS = "equals"
    NOT_EQUALS = "not_equals"
    IN = "in"
    NOT_IN = "not_in"
    GREATER_THAN = "greater_than"
    GREATER_THAN_OR_EQUAL = "greater_than_or_equal"
    LESS_THAN = "less_than"
    LESS_THAN_OR_EQUAL = "less_than_or_equal"
    EXISTS = "exists"


class VectorFilterCondition(StrictModel):
    """One condition on a payload field."""

    field: str = Field(min_length=1)
    operator: FilterOperator = FilterOperator.EQUALS
    value: Any = None


class VectorFilter(StrictModel):
    """Payload conditions a point must, should and must not match."""

    must: list[VectorFilterCondition] = Field(default_factory=list)
    should: list[VectorFilterCondition] = Field(default_factory=list)
    must_not: list[VectorFilterCondition] = Field(default_factory=list)


class SparseVector(StrictModel):
    """A sparse vector as sorted, unique indices and their positive values."""

    indices: list[int]
    values: list[float]

    @model_validator(mode="after")
    def validate_lengths(self) -> SparseVector:
        """Reject unpaired, negative, unsorted or repeated indices and non-positive values."""
        if len(self.indices) != len(self.values):
            raise ValueError("sparse indices and values must have equal lengths")
        if any(index < 0 for index in self.indices):
            raise ValueError("sparse indices must be non-negative")
        if self.indices != sorted(self.indices):
            raise ValueError("sparse indices must be sorted")
        if len(set(self.indices)) != len(self.indices):
            raise ValueError("sparse indices must be unique")
        if not all(isfinite(value) and value > 0 for value in self.values):
            raise ValueError("sparse values must be finite and positive")
        return self


class VectorIndexSpec(StrictModel):
    """Describes one logical vector index independently of its backend.

    Attributes:
        index_name: Logical index name.
        dimension: Length of each dense vector.
        distance: Similarity measure of the dense vectors.
        tenant_scoped: Every point belongs to one tenant.
        metadata_indexes: Payload fields indexed for filtering.
        float_metadata_indexes: The members of ``metadata_indexes`` that hold numbers and
            are range-filtered. A backend cannot infer that from an empty collection, and
            a keyword index on a number leaves every range filter on it scanning all points.
        dense_vector_name: Name of the dense vector, or ``None`` for an unnamed one.
        sparse_vector_name: Name of the sparse vector, or ``None`` when there is none.
        sparse_idf: The backend weights sparse terms by inverse document frequency.
        tenant_index: The member of ``metadata_indexes`` that holds the tenant label, which
            a backend may use to store each tenant's points together. ``None`` for none.
    """

    index_name: str = Field(min_length=1)
    dimension: int = Field(ge=1)
    distance: VectorDistance = VectorDistance.COSINE
    tenant_scoped: bool = True
    metadata_indexes: list[str] = Field(default_factory=list)
    float_metadata_indexes: list[str] = Field(default_factory=list)
    dense_vector_name: str | None = None
    sparse_vector_name: str | None = None
    sparse_idf: bool = True
    tenant_index: str | None = None

    @model_validator(mode="after")
    def validate_float_indexes(self) -> VectorIndexSpec:
        """Reject a float index that is not also a metadata index."""
        if not set(self.float_metadata_indexes) <= set(self.metadata_indexes):
            raise ValueError("float metadata indexes must also be metadata indexes")
        return self

    @model_validator(mode="after")
    def validate_tenant_index(self) -> VectorIndexSpec:
        """Reject a tenant index that is not also a metadata index."""
        if self.tenant_index is not None and self.tenant_index not in self.metadata_indexes:
            raise ValueError("the tenant index must also be a metadata index")
        return self

    @model_validator(mode="after")
    def validate_vector_names(self) -> VectorIndexSpec:
        """Reject a sparse vector without a named dense vector, or two vectors of one name."""
        if self.sparse_vector_name is not None and self.dense_vector_name is None:
            raise ValueError("a sparse vector collection requires a named dense vector")
        if (
            self.dense_vector_name is not None
            and self.sparse_vector_name is not None
            and self.dense_vector_name == self.sparse_vector_name
        ):
            raise ValueError("dense and sparse vector names must differ")
        return self


class VectorIndexRecord(StrictModel):
    """One provider-independent dense/sparse index record."""

    id: str = Field(min_length=1)
    tenant_id: TenantId
    vector: list[float]
    sparse_vector: SparseVector | None = None
    named_vectors: dict[str, list[float]] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("vector")
    @classmethod
    def validate_vector(cls, value: list[float]) -> list[float]:
        """Reject an empty dense vector or one holding a value that is not finite."""
        return _validate_dense_vector(value)


@dataclass(frozen=True, slots=True)
class SystemIndexRead:
    """A read of an index whose points carry no source labels, such as memories.

    Attributes:
        index_name: The index read; it must be in ``SYSTEM_READ_INDEXES``.
    """

    index_name: str

    def __post_init__(self) -> None:
        """Reject an index that holds source-labelled points."""
        if self.index_name not in SYSTEM_READ_INDEXES:
            raise ValueError("a system index read needs an index in SYSTEM_READ_INDEXES")


type VectorAccess = AccessScope | SystemIndexRead


def require_vector_access(access: object, *, index_name: str, tenant_id: TenantId) -> VectorAccess:
    """Return ``access`` when it may read ``index_name`` for ``tenant_id``, or refuse.

    Every vector search runs this before any I/O, so a missing scope never reaches a store.

    Args:
        access: The caller's scope or a system read; anything else, ``None`` included, is refused.
        index_name: Index about to be read.
        tenant_id: Tenant the search runs for.

    Returns:
        ``access`` unchanged.

    Raises:
        HarborAccessFilterRequiredError: ``access`` is missing, reaches nothing, names another
            tenant, or is a system read of another index.
    """
    match access:
        case AccessScope() as scope if (
            scope.coverage is not ScopeCoverage.NOTHING and scope.tenant_id == tenant_id
        ):
            return scope
        case SystemIndexRead() as read if read.index_name == index_name:
            return read
        case _:
            raise HarborAccessFilterRequiredError(VECTOR_ACCESS_REQUIRED_MESSAGE)


class VectorSearchQuery(StrictModel):
    """Describes a validated vector search query."""

    index_name: str = Field(min_length=1)
    vector: list[float]
    top_k: int = Field(default=10, ge=1, le=1000)
    score_threshold: float | None = Field(default=None, ge=0, le=1)
    filters: VectorFilter | None = None
    include_vectors: bool = False
    include_payload: bool = True
    offset: int = Field(default=0, ge=0)

    @field_validator("vector")
    @classmethod
    def validate_vector(cls, value: list[float]) -> list[float]:
        """Reject an empty query vector or one holding a value that is not finite."""
        return _validate_dense_vector(value, label="query")


class SparseSearchQuery(StrictModel):
    """Describes a validated sparse-vector search query."""

    index_name: str = Field(min_length=1)
    sparse_vector: SparseVector
    top_k: int = Field(default=10, ge=1, le=1000)
    score_threshold: float | None = Field(default=None, ge=0, le=1)
    filters: VectorFilter | None = None
    include_vectors: bool = False
    include_payload: bool = True
    offset: int = Field(default=0, ge=0)


class HybridSearchQuery(VectorSearchQuery):
    """Describes a validated hybrid search query."""

    sparse_vector: SparseVector
    dense_weight: float = Field(default=0.7, ge=0, le=1)


class VectorSearchResult(StrictModel):
    """One point a vector search returned, with its scores.

    Attributes:
        id: Point ID.
        score: Rank score from 0 to 1. On the hybrid lane it is a reciprocal-rank fusion
            value rescaled into that range, so the top hit sits near 1.0 whether or not
            anything matched.
        raw_score: Score as the backend returned it.
        relevance: The point's measured dense similarity to the query (cosine, clamped at
            zero, 0 to 1), the only number here a caller may threshold on. ``None`` when
            the lane cannot say, such as a point scored only by unbounded sparse BM25.
        payload: Stored payload of the point.
        vector: Dense vector, when the query asked for vectors.
    """

    id: str
    score: float = Field(ge=0, le=1)
    raw_score: float
    relevance: float | None = Field(default=None, ge=0, le=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    vector: list[float] | None = None


class VectorIndexScanPage(StrictModel):
    """One page of index records and the cursor of the next page."""

    records: list[VectorIndexRecord]
    next_cursor: str | None = None


class VectorStoreCapabilities(StrictModel):
    """Describes supported vector store features."""

    supports_dense_vectors: bool = True
    supports_sparse_vectors: bool = False
    supports_named_vectors: bool = False
    supports_hybrid_search: bool = False
    supports_metadata_filtering: bool = True
    supports_delete_by_filter: bool = False
    supports_full_text_search: bool = False
    supports_quantization: bool = False
    supports_index_aliases: bool = False
    supports_transactions: bool = False
    supports_pagination: bool = True
