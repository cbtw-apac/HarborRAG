"""Every VectorPayloadMaintenancePort counts and stamps payloads alike: the fake and Qdrant."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

import pytest
import pytest_asyncio
from qdrant_client import AsyncQdrantClient

from harborrag_adapters.repositories.vector.qdrant import (
    QdrantDeployment,
    QdrantVectorConfig,
    QdrantVectorRepository,
)
from harborrag_core.contracts.errors import StorageNotFoundError
from harborrag_core.indexing import (
    FilterOperator,
    SparseVector,
    VectorFilter,
    VectorFilterCondition,
    VectorIndexRecord,
)
from harborrag_core.ingestion.labels import (
    LABEL_PAYLOAD_KEYS,
    LABEL_SOURCE_KEY,
    LABEL_TENANT_KEY,
    SourceLabels,
)
from harborrag_core.ports.labels import VectorPayloadMaintenancePort
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.testing.label_fakes import InMemoryVectorPayloads
from harborrag_engine.ingestion import EVIDENCE_INDEX, VectorProjectionPolicy
from harborrag_engine.ingestion.projections.vector import SourceFieldIndex

TENANT = "CANARY-TENANT-A"
DOCUMENTS = ("doc-alpha", "doc-beta")
LABELS = SourceLabels(tenant_id=TENANT, project_id="project-one", source_id="source-one")
OTHER_LABELS = SourceLabels(tenant_id=TENANT, project_id="project-one", source_id="source-two")
DIMENSION = 3
BACKENDS = [
    pytest.param("in_memory", marks=pytest.mark.unit),
    pytest.param("embedded", marks=pytest.mark.contract),
    pytest.param("live", marks=pytest.mark.integration),
]
MISSING_INDEX = "no_such_index"
NUMBER_FIELD = "story_points"
"""A payload field indexed as a number, like a source field declared as a number facet."""

pytestmark = [
    pytest.mark.acl,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

Vectors = dict[str, object]


def point_id(number: int) -> str:
    """Return the stable ID of synthetic point ``number``."""
    return str(uuid5(NAMESPACE_URL, f"payload-contract:{number}"))


def evidence_payload(number: int, document_id: str) -> dict[str, object]:
    """Return the payload of an evidence point, with no labels yet."""
    return {
        "document_id": document_id,
        "document_version_id": f"{document_id}-v1",
        "content": f"synthetic passage {number}",
    }


def seed_records(count: int) -> list[VectorIndexRecord]:
    """Return ``count`` evidence points, alternating over the two documents."""
    return [
        VectorIndexRecord(
            id=point_id(number),
            tenant_id=TENANT,
            vector=[float(number + 1), 0.5, 0.25],
            named_vectors={},
            sparse_vector=SparseVector(indices=[number, number + 100], values=[1.0, 2.0]),
            payload=evidence_payload(number, DOCUMENTS[number % 2]),
        )
        for number in range(count)
    ]


def mislabelled(labels: SourceLabels, documents: Sequence[str] = DOCUMENTS) -> VectorFilter:
    """Return the filter that matches points of ``documents`` missing a label or differing."""
    return VectorFilter(
        must=[
            VectorFilterCondition(
                field="document_id", operator=FilterOperator.IN, value=list(documents)
            )
        ],
        should=[
            VectorFilterCondition(field=key, operator=FilterOperator.NOT_EQUALS, value=value)
            for key, value in labels.payload().items()
        ],
    )


def of_document(document_id: str) -> VectorFilter:
    """Return the filter that matches the points of one document."""
    return VectorFilter(
        must=[
            VectorFilterCondition(
                field="document_id", operator=FilterOperator.EQUALS, value=document_id
            )
        ]
    )


def without_source_label(known: Sequence[str]) -> VectorFilter:
    """Return the collection-wide filter for points whose source label is not a known one."""
    return VectorFilter(
        must_not=[
            VectorFilterCondition(
                field=LABEL_SOURCE_KEY, operator=FilterOperator.IN, value=list(known)
            )
        ]
    )


class PayloadWorld(Protocol):
    """One vector store under test, with a way to seed and read it back."""

    @property
    def store(self) -> VectorPayloadMaintenancePort:
        """The port under test."""
        ...

    @property
    def context(self) -> StorageOperationContext:
        """The storage context of the tenant."""
        ...

    async def seed(self, records: Sequence[VectorIndexRecord]) -> None:
        """Store the records in the tenant's evidence index."""
        ...

    async def payload(self, number: int) -> Mapping[str, object]:
        """Return the stored payload of point ``number``."""
        ...

    async def vectors(self, number: int) -> Vectors:
        """Return every stored vector of point ``number`` in a comparable form."""
        ...


class InMemoryWorld:
    """``PayloadWorld`` over the in-memory fake.

    Args:
        fake: The fake the port runs on.
    """

    def __init__(self, fake: InMemoryVectorPayloads) -> None:
        self._fake = fake
        self._context = StorageOperationContext.system(tenant_id=TENANT)

    @property
    def store(self) -> VectorPayloadMaintenancePort:
        """The fake."""
        return self._fake

    @property
    def context(self) -> StorageOperationContext:
        """The storage context of the tenant."""
        return self._context

    async def seed(self, records: Sequence[VectorIndexRecord]) -> None:
        """Add the records to the fake."""
        for record in records:
            self._fake.add_point(
                TENANT, EVIDENCE_INDEX, record.id, vector=record.vector, payload=record.payload
            )

    async def payload(self, number: int) -> Mapping[str, object]:
        """Return the point's payload."""
        return self._fake.payload(TENANT, EVIDENCE_INDEX, point_id(number))

    async def vectors(self, number: int) -> Vectors:
        """Return the point's dense vector."""
        return {"dense": self._fake.vector(TENANT, EVIDENCE_INDEX, point_id(number))}


class QdrantWorld:
    """``PayloadWorld`` over a Qdrant collection made by ``QdrantVectorRepository``.

    Args:
        repository: The repository whose collection holds the points.
        raw: The raw client on the same Qdrant, used to read points back with vectors.
    """

    def __init__(self, repository: QdrantVectorRepository, raw: AsyncQdrantClient) -> None:
        self._repository = repository
        self._raw = raw
        self._context = StorageOperationContext.system(tenant_id=TENANT)

    @property
    def store(self) -> VectorPayloadMaintenancePort:
        """The repository."""
        return self._repository

    @property
    def context(self) -> StorageOperationContext:
        """The storage context of the tenant."""
        return self._context

    async def seed(self, records: Sequence[VectorIndexRecord]) -> None:
        """Create the evidence collection if needed, then upsert the records."""
        policy = VectorProjectionPolicy(
            dimension=DIMENSION,
            field_indexes={TENANT: (SourceFieldIndex(NUMBER_FIELD, numeric=True),)},
        )
        spec = policy.index(EVIDENCE_INDEX, tenant_id=TENANT)
        await self._repository.ensure_index(spec, context=self._context)
        await self._repository.upsert_records(EVIDENCE_INDEX, records, context=self._context)

    async def _stored(self, number: int) -> object:
        name = self._repository._queries.collection_name(EVIDENCE_INDEX, self._context)
        (stored,) = await self._raw.retrieve(
            name, ids=[point_id(number)], with_payload=True, with_vectors=True
        )
        return stored

    async def payload(self, number: int) -> Mapping[str, object]:
        """Return the point's payload."""
        stored = await self._stored(number)
        return dict(stored.payload or {})  # type: ignore[attr-defined]  # retrieve returns Record

    async def vectors(self, number: int) -> Vectors:
        """Return the point's named vectors as plain tuples."""
        stored = await self._stored(number)
        vectors = stored.vector  # type: ignore[attr-defined]  # retrieve returns Record
        assert isinstance(vectors, dict)
        return {name: _comparable(value) for name, value in vectors.items()}


def _comparable(value: object) -> object:
    """Turn a dense list or a sparse vector into a tuple that compares by value."""
    if isinstance(value, list):
        return tuple(value)
    indices = getattr(value, "indices", None)
    values = getattr(value, "values", None)
    assert indices is not None
    assert values is not None
    return (tuple(indices), tuple(values))


@pytest_asyncio.fixture(params=BACKENDS)
async def payload_store(request: pytest.FixtureRequest) -> AsyncIterator[PayloadWorld]:
    """Yield the parametrized store: the fake, an embedded Qdrant or a live one.

    The live parameter makes a fresh ``acl_<hex>`` namespace and deletes its collections.
    """
    match request.param:
        case "in_memory":
            yield InMemoryWorld(InMemoryVectorPayloads())
            return
        case "embedded":
            repository = QdrantVectorRepository(
                QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED)
            )
            await repository.connect()
            try:
                yield QdrantWorld(repository, repository._database.raw)
            finally:
                await repository.close()
        case "live":
            url = request.getfixturevalue("acl_qdrant_url")
            namespace = f"acl_{secrets.token_hex(6)}"
            repository = QdrantVectorRepository(
                QdrantVectorConfig(url=url, prefer_grpc=False, namespace_prefix=namespace)
            )
            raw = AsyncQdrantClient(url=url, prefer_grpc=False)
            await repository.connect()
            try:
                yield QdrantWorld(repository, raw)
            finally:
                for item in (await raw.get_collections()).collections:
                    if namespace in item.name:
                        await raw.delete_collection(item.name)
                await raw.close()
                await repository.close()
        case other:
            raise ValueError(f"unknown payload store {other!r}")


@pytest.mark.asyncio
async def test_count_records_applies_must_should_and_not_equals(
    payload_store: PayloadWorld,
) -> None:
    """Kills the mutant that drops ``should`` or reads NOT_EQUALS as a plain match.

    The mislabelled filter must count 6 before any label, 0 after, 1 once one point's source
    label changes. Dropping ``should`` counts 6 after labelling; reading NOT_EQUALS as EQUALS
    counts 0 before labelling.
    """
    await payload_store.seed(seed_records(6))
    store, context = payload_store.store, payload_store.context
    unlabelled = await store.count_records(EVIDENCE_INDEX, mislabelled(LABELS), context=context)
    await store.set_payload(EVIDENCE_INDEX, VectorFilter(), LABELS.payload(), context=context)
    labelled = await store.count_records(EVIDENCE_INDEX, mislabelled(LABELS), context=context)
    await store.set_payload(
        EVIDENCE_INDEX,
        VectorFilter(must=[VectorFilterCondition(field="content", value="synthetic passage 0")]),
        {LABEL_SOURCE_KEY: OTHER_LABELS.source_id},
        context=context,
    )
    drifted = await store.count_records(EVIDENCE_INDEX, mislabelled(LABELS), context=context)
    assert (unlabelled, labelled, drifted) == (6, 0, 1)


@pytest.mark.asyncio
async def test_count_counts_points_missing_the_key_under_not_in(
    payload_store: PayloadWorld,
) -> None:
    """Kills the mutant that counts only points that hold the key under NOT_IN.

    A point with no ``harbor_source_id`` at all is unlabelled, so the collection-wide check
    counts it with the points whose source is unknown.
    """
    await payload_store.seed(seed_records(6))
    store, context = payload_store.store, payload_store.context
    await store.set_payload(
        EVIDENCE_INDEX, of_document(DOCUMENTS[0]), LABELS.payload(), context=context
    )
    await store.set_payload(
        EVIDENCE_INDEX,
        VectorFilter(must=[VectorFilterCondition(field="content", value="synthetic passage 1")]),
        {LABEL_SOURCE_KEY: "source-gone"},
        context=context,
    )
    unlabelled = await store.count_records(
        EVIDENCE_INDEX, without_source_label([LABELS.source_id]), context=context
    )
    assert unlabelled == 3


@pytest.mark.asyncio
async def test_count_compares_a_number_by_value(payload_store: PayloadWorld) -> None:
    """Kills the mutant that sends a number to Qdrant as an exact ``match``.

    Source fields store their numbers as decimals. With ``match``, a live server finds no
    point for the whole number 5 and leaves none out for "not 5". It refuses a decimal.
    """
    records = [
        record.model_copy(update={"payload": {**record.payload, NUMBER_FIELD: points}})
        for record, points in zip(seed_records(2), (5.0, 3.5), strict=True)
    ]
    await payload_store.seed(records)

    async def count(operator: FilterOperator, value: float) -> int:
        condition = VectorFilterCondition(field=NUMBER_FIELD, operator=operator, value=value)
        return await payload_store.store.count_records(
            EVIDENCE_INDEX, VectorFilter(must=[condition]), context=payload_store.context
        )

    assert await count(FilterOperator.EQUALS, 5) == 1
    assert await count(FilterOperator.EQUALS, 3.5) == 1
    assert await count(FilterOperator.EQUALS, 4) == 0
    assert await count(FilterOperator.NOT_EQUALS, 5) == 1
    assert await count(FilterOperator.NOT_EQUALS, 3.5) == 1


@pytest.mark.asyncio
async def test_set_payload_merges_and_keeps_every_other_key(payload_store: PayloadWorld) -> None:
    """Kills the mutant that calls ``overwrite_payload`` instead of ``set_payload``.

    Overwriting erases ``content`` and ``document_version_id``; merging keeps them.
    """
    await payload_store.seed(seed_records(6))
    await payload_store.store.set_payload(
        EVIDENCE_INDEX, VectorFilter(), LABELS.payload(), context=payload_store.context
    )
    for number in range(6):
        assert await payload_store.payload(number) == {
            **evidence_payload(number, DOCUMENTS[number % 2]),
            **LABELS.payload(),
        }


@pytest.mark.asyncio
async def test_set_payload_touches_only_the_filtered_points(payload_store: PayloadWorld) -> None:
    """Kills the mutant that drops the filter and stamps every point of the collection."""
    await payload_store.seed(seed_records(6))
    await payload_store.store.set_payload(
        EVIDENCE_INDEX,
        of_document(DOCUMENTS[0]),
        LABELS.payload(),
        context=payload_store.context,
    )
    for number in range(6):
        stamped = await payload_store.payload(number)
        expected = number % 2 == 0
        assert all(key in stamped for key in LABEL_PAYLOAD_KEYS) is expected
        assert (LABEL_TENANT_KEY in stamped) is expected


@pytest.mark.asyncio
async def test_set_payload_keeps_point_ids_and_vectors(payload_store: PayloadWorld) -> None:
    """Kills the mutant that implements ``set_payload`` as a re-upsert with zeroed vectors.

    A re-upsert or a delete and re-insert under new IDs changes a vector or makes the old ID
    unreadable.

    100 points keep their IDs and dense and sparse vectors.
    """
    await payload_store.seed(seed_records(100))
    before = [await payload_store.vectors(number) for number in range(100)]
    await payload_store.store.set_payload(
        EVIDENCE_INDEX, VectorFilter(), LABELS.payload(), context=payload_store.context
    )
    after = [await payload_store.vectors(number) for number in range(100)]
    assert after == before
    sources = {(await payload_store.payload(number))[LABEL_SOURCE_KEY] for number in range(100)}
    assert sources == {LABELS.source_id}


@pytest.mark.asyncio
async def test_count_and_set_payload_on_a_missing_collection_raise(
    payload_store: PayloadWorld,
) -> None:
    """Kills the mutant that returns 0 or does nothing when the collection is missing (ERR-2).

    A missing collection is a failure, never an empty answer.
    """
    store, context = payload_store.store, payload_store.context
    with pytest.raises(StorageNotFoundError):
        await store.count_records(MISSING_INDEX, VectorFilter(), context=context)
    with pytest.raises(StorageNotFoundError):
        await store.set_payload(MISSING_INDEX, VectorFilter(), LABELS.payload(), context=context)
