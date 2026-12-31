"""Storage schemas are strict, frozen and typed, and a storage context carries its access."""

from datetime import UTC, datetime
from math import inf

import pytest
from chunking_test_fixtures import make_chunk
from pydantic import Field, TypeAdapter, ValidationError

from harborrag_core.base import StrictModel, utc_now
from harborrag_core.chunking import ChunkRecord
from harborrag_core.schemas.ids import ChunkId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.schemas.vector import VectorIndexRecord, VectorIndexSpec, VectorSearchQuery
from harborrag_core.security import AccessContext

pytestmark = pytest.mark.unit


def test_chunk_records_use_the_canonical_identity_shape() -> None:
    """A chunk record keeps the identity, order and kind it was built with."""
    record = make_chunk()

    assert record.logical_chunk_id == "logical-chunk:stable"
    assert record.chunk_id == "chunk:exact"
    assert record.document_version_id == "document-version-7"
    assert record.ordinal == 2
    assert record.record_kind.value == "evidence"
    assert record.chunk_kind.value == "text"


def test_chunk_record_rejects_the_removed_storage_id_alias() -> None:
    """The removed ``artifact_revision_id`` field is refused, not ignored."""
    values = make_chunk().model_dump()
    values["artifact_revision_id"] = "artifact-revision-1"
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ChunkRecord.model_validate(values)


def test_vector_index_spec_allows_distinct_or_absent_dense_and_sparse_names() -> None:
    """An index needs no vector names, or two different ones."""
    VectorIndexSpec(index_name="idx", dimension=8)
    VectorIndexSpec(index_name="idx", dimension=8, dense_vector_name="dense")
    VectorIndexSpec(
        index_name="idx", dimension=8, dense_vector_name="dense", sparse_vector_name="sparse"
    )


def test_vector_index_spec_rejects_identical_dense_and_sparse_names() -> None:
    """One name cannot hold both the dense and the sparse vector."""
    with pytest.raises(ValidationError, match="must differ"):
        VectorIndexSpec(
            index_name="idx", dimension=8, dense_vector_name="shared", sparse_vector_name="shared"
        )


def test_vector_index_spec_requires_a_dense_name_when_sparse_is_set() -> None:
    """A named sparse vector needs a named dense vector beside it."""
    with pytest.raises(ValidationError, match="named dense vector"):
        VectorIndexSpec(index_name="idx", dimension=8, sparse_vector_name="sparse")


class _StampedEntry(StrictModel):
    key: str
    created_at: datetime = Field(default_factory=utc_now)


def test_storage_schemas_are_strict_frozen_and_use_utc_timestamps() -> None:
    """A strict model refuses unknown fields and later changes, and stamps UTC."""
    entry = _StampedEntry(key="key")

    assert entry.created_at.tzinfo is UTC
    with pytest.raises(ValidationError):
        _StampedEntry(key="key", unknown=True)
    with pytest.raises(ValidationError):
        entry.key = "other"


def test_storage_identifiers_are_normalized_by_pydantic() -> None:
    """A storage ID loses the spaces around it and gets its own ID type."""
    chunk_id = TypeAdapter(ChunkId).validate_python(" chunk-a ")

    assert chunk_id == "chunk-a"
    assert type(chunk_id) is ChunkId


def test_a_storage_context_refuses_a_padded_tenant() -> None:
    """A tenant ID is never trimmed, unlike other storage IDs.

    Mutant killed: ``AccessContext`` left to the ID type, which strips the tenant first.
    """
    with pytest.raises(ValidationError, match="must not hold whitespace"):
        StorageOperationContext.system(tenant_id=" tenant-a ")


def test_storage_context_preserves_the_authenticated_principal() -> None:
    """A storage context carries the access it was built from, unchanged."""
    access = AccessContext(principal_id="user-1", tenant_id="tenant-a")

    context = StorageOperationContext.for_access(access, operation_kind="retrieve")

    assert context.access is access
    assert context.access.principal_id == "user-1"
    assert context.operation_kind == "retrieve"


@pytest.mark.parametrize(
    ("model", "kwargs"),
    [
        (VectorIndexRecord, {"id": "point", "tenant_id": "tenant", "vector": []}),
        (VectorSearchQuery, {"index_name": "docs", "vector": [inf]}),
    ],
)
def test_dense_vectors_must_be_non_empty_and_finite(
    model: type[VectorIndexRecord] | type[VectorSearchQuery],
    kwargs: dict[str, object],
) -> None:
    """An empty dense vector, or one holding infinity, is refused."""
    with pytest.raises(ValidationError):
        model(**kwargs)
