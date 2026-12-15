"""In-memory stand-ins for the Qdrant models and client that the vector adapter tests use."""

from __future__ import annotations

from enum import StrEnum
from types import SimpleNamespace
from typing import Any

from harborrag_adapters.repositories.vector.qdrant.config import QdrantVectorConfig

type CallArguments = dict[str, object]
"""The keyword arguments one fake client call received."""


class ModelValue:
    """A Qdrant model whose constructor keywords become attributes."""

    def __init__(self, **values: object) -> None:
        self.__dict__.update(values)

    def __eq__(self, other: object) -> bool:
        """Compare two models by type and keyword values."""
        if not isinstance(other, ModelValue):
            return NotImplemented
        return type(self) is type(other) and self.__dict__ == other.__dict__

    __hash__ = None  # type: ignore[assignment]  # equal-by-value models are unhashable


class Filter(ModelValue):
    """A fake ``Filter``."""


class FilterSelector(ModelValue):
    """A fake ``FilterSelector``."""


class FieldCondition(ModelValue):
    """A fake ``FieldCondition``."""


class MatchValue(ModelValue):
    """A fake ``MatchValue``."""


class MatchAny(ModelValue):
    """A fake ``MatchAny``."""


class HasIdCondition(ModelValue):
    """A fake ``HasIdCondition``."""


class SparseVector(ModelValue):
    """A fake ``SparseVector``."""


class KeywordIndexParams(ModelValue):
    """A fake ``KeywordIndexParams``."""


class IsNullCondition(ModelValue):
    """A fake ``IsNullCondition``."""


class PayloadField(ModelValue):
    """A fake ``PayloadField``."""


class Range(ModelValue):
    """A fake ``Range``."""


class VectorParams(ModelValue):
    """A fake ``VectorParams``."""


class SparseVectorParams(ModelValue):
    """A fake ``SparseVectorParams``."""


class PointStruct(ModelValue):
    """A fake ``PointStruct``."""


class Distance(StrEnum):
    """Distance metrics of the fake models."""

    COSINE = "Cosine"
    DOT = "Dot"
    EUCLID = "Euclid"
    MANHATTAN = "Manhattan"


class Modifier(StrEnum):
    """Sparse vector modifiers of the fake models."""

    IDF = "idf"


class FakeModels:
    """The subset of ``qdrant_client.models`` that point and filter tests read."""

    Distance = Distance
    Modifier = Modifier
    Filter = Filter
    FilterSelector = FilterSelector
    FieldCondition = FieldCondition
    MatchValue = MatchValue
    MatchAny = MatchAny
    HasIdCondition = HasIdCondition
    SparseVector = SparseVector


class FakeRawQdrant:
    """Raw async Qdrant client that records calls and serves canned points.

    ``schema_reads`` names each ``collection_exists`` and ``get_collection`` call, the reads
    a search makes before its query when the collection's spec is not cached.
    """

    def __init__(self) -> None:
        self.delete_calls: list[CallArguments] = []
        self.delete_collection_calls: list[str] = []
        self.query_calls: list[CallArguments] = []
        self.facet_calls: list[CallArguments] = []
        self.schema_reads: list[str] = []
        self.points: list[Any] = []
        self.dense_points: list[Any] | None = None
        self.sparse_points: list[Any] | None = None
        self.exists = True

    async def collection_exists(self, name: str) -> bool:
        """Record the read and report whether the collection exists, whatever its name."""
        del name
        self.schema_reads.append("collection_exists")
        return self.exists

    async def get_collection(self, name: str) -> SimpleNamespace:
        """Record the read and return an unnamed 3-dimensional cosine collection."""
        del name
        self.schema_reads.append("get_collection")
        vectors = SimpleNamespace(size=3, distance=Distance.COSINE)
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=vectors)))

    async def facet(self, **kwargs: object) -> SimpleNamespace:
        """Record the facet request and return no values."""
        self.facet_calls.append(kwargs)
        return SimpleNamespace(hits=[])

    async def delete(self, **kwargs: object) -> None:
        """Record a point deletion."""
        self.delete_calls.append(kwargs)

    async def delete_collection(self, *, collection_name: str) -> None:
        """Record a collection deletion."""
        self.delete_collection_calls.append(collection_name)

    async def query_points(self, **kwargs: object) -> SimpleNamespace:
        """Record the query and return the page of canned points for its vector lane."""
        self.query_calls.append(kwargs)
        offset = kwargs.get("offset", 0)
        limit = kwargs["limit"]
        assert isinstance(offset, int)
        assert isinstance(limit, int)
        selected = self.points
        if kwargs.get("using") == "dense" and self.dense_points is not None:
            selected = self.dense_points
        if kwargs.get("using") == "sparse" and self.sparse_points is not None:
            selected = self.sparse_points
        return SimpleNamespace(points=selected[offset : offset + limit])


class FakeQdrantClient:
    """Database client of a remote Qdrant that wraps a fake raw client."""

    deployment = "remote"
    storage = "remote"
    is_connected = True

    def __init__(self, raw: FakeRawQdrant) -> None:
        self.raw = raw


class KeywordIndexType(StrEnum):
    """Keyword index types of the fake models."""

    KEYWORD = "keyword"


class ExtendedModels(FakeModels):
    """Fake models that also cover collections, payload indexes and points."""

    KeywordIndexParams = KeywordIndexParams
    KeywordIndexType = KeywordIndexType
    IsNullCondition = IsNullCondition
    PayloadField = PayloadField
    Range = Range
    VectorParams = VectorParams
    SparseVectorParams = SparseVectorParams
    Modifier = Modifier
    PointStruct = PointStruct

    class PayloadSchemaType(StrEnum):
        """Payload index kinds of the fake models."""

        BOOL = "bool"
        KEYWORD = "keyword"
        INTEGER = "integer"
        FLOAT = "float"


class ExtendedRawQdrant(FakeRawQdrant):
    """Fake raw client that also describes its collection and records writes."""

    def __init__(self) -> None:
        super().__init__()
        self.existing_dimension = 3
        self.existing_distance: Distance | str = Distance.COSINE
        self.existing_payload_schema: dict[str, object] = {}
        self.named_vectors = False
        self.sparse_vectors = False
        self.create_collection_calls: list[CallArguments] = []
        self.create_payload_index_calls: list[CallArguments] = []
        self.delete_payload_index_calls: list[CallArguments] = []
        self.upsert_calls: list[CallArguments] = []
        self.retrieve_records: list[Any] = []
        self.scroll_records: list[Any] = []
        self.scroll_next_offset: object = None

    async def get_collection(self, name: str) -> SimpleNamespace:
        """Record the read and describe the collection as the test configured it."""
        del name
        self.schema_reads.append("get_collection")
        vectors: SimpleNamespace | dict[str, SimpleNamespace]
        if self.named_vectors:
            vectors = {
                "dense": SimpleNamespace(
                    size=self.existing_dimension, distance=self.existing_distance
                )
            }
        else:
            vectors = SimpleNamespace(size=self.existing_dimension, distance=self.existing_distance)
        return SimpleNamespace(
            config=SimpleNamespace(
                params=SimpleNamespace(
                    vectors=vectors,
                    sparse_vectors=(
                        {"sparse": SimpleNamespace(modifier=Modifier.IDF)}
                        if self.sparse_vectors
                        else {}
                    ),
                )
            ),
            payload_schema=self.existing_payload_schema,
        )

    async def create_collection(self, **kwargs: object) -> None:
        """Record a collection creation."""
        self.create_collection_calls.append(kwargs)

    async def create_payload_index(self, **kwargs: object) -> None:
        """Record a payload index creation."""
        self.create_payload_index_calls.append(kwargs)

    async def delete_payload_index(self, **kwargs: object) -> None:
        """Record a payload index deletion."""
        self.delete_payload_index_calls.append(kwargs)

    async def upsert(self, **kwargs: object) -> None:
        """Record an upsert."""
        self.upsert_calls.append(kwargs)

    async def retrieve(self, **kwargs: object) -> list[Any]:
        """Return the canned records."""
        del kwargs
        return self.retrieve_records

    async def scroll(self, **kwargs: object) -> tuple[list[Any], object]:
        """Return the canned records and next offset."""
        del kwargs
        return self.scroll_records, self.scroll_next_offset


class ExtendedQdrantClient(FakeQdrantClient):
    """Fake client with a connection lifecycle and a ping that can fail."""

    def __init__(
        self,
        raw: FakeRawQdrant,
        *,
        is_connected: bool = True,
        ping_error: Exception | None = None,
    ) -> None:
        super().__init__(raw)
        self.is_connected = is_connected
        self._ping_error = ping_error
        self.connect_calls = 0
        self.close_calls = 0

    async def connect(self) -> None:
        """Count the call and mark the client connected."""
        self.connect_calls += 1
        self.is_connected = True

    async def close(self) -> None:
        """Count the call and mark the client disconnected."""
        self.close_calls += 1
        self.is_connected = False

    async def ping(self) -> None:
        """Raise the configured error, if any."""
        if self._ping_error is not None:
            raise self._ping_error


class Condition:
    """A filter condition with the attributes the adapter reads."""

    def __init__(self, *, field: str, operator: object, value: object = None) -> None:
        self.field = field
        self.operator = operator
        self.value = value


def make_config() -> QdrantVectorConfig:
    """Return a remote Qdrant configuration that never connects."""
    return QdrantVectorConfig(
        url="http://qdrant.invalid",
        allow_insecure_remote=True,
    )
