"""Every vector repository refuses a read without the caller's scope, before touching its store.

The suite runs against the engine fake, an embedded Qdrant and a Qdrant server. The Qdrant
parameters count every call that reaches the raw client.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol

import pytest
import pytest_asyncio

from harborrag_adapters.repositories.vector.qdrant import (
    QdrantDBClient,
    QdrantDeployment,
    QdrantVectorConfig,
    QdrantVectorRepository,
)
from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.indexing import (
    HybridSearchQuery,
    SparseSearchQuery,
    SparseVector,
    VectorAccess,
    VectorSearchQuery,
)
from harborrag_core.ports.storage import VectorRepositoryPort
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessScope
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import EVIDENCE_INDEX, VectorProjectionPolicy
from harborrag_engine.testing.retrieval_fakes import (
    FakeVectorRepository,
    MixedVectorRepository,
    TopologyVectors,
    reader_access,
)

pytestmark = pytest.mark.acl

VECTOR_CONTRACT_IMPLEMENTATIONS: tuple[str, ...] = (
    "harborrag_adapters.repositories.vector.qdrant.repository:QdrantVectorRepository",
    "harborrag_engine.testing.retrieval_fakes:FakeVectorRepository",
    "harborrag_engine.testing.retrieval_fakes:MixedVectorRepository",
    "harborrag_engine.testing.retrieval_fakes:TopologyVectors",
)
"""The ``module:Qualname`` of every vector read implementation the worlds run.

The root coverage gate reads this tuple, so a new vector reader must be listed here or
named there as a delegate.
"""

TENANT = TenantId("CANARY-TENANT-A")
OTHER_TENANT = TenantId("CANARY-TENANT-B")
CONTEXT = StorageOperationContext.for_access(reader_access(TENANT))
DENSE = [1.0, 0.0, 0.0]
SPARSE = SparseVector(indices=[3], values=[1.0])

type Read = Callable[[VectorRepositoryPort, VectorAccess], Awaitable[object]]
"""One read method of the vector port, called with the access to test."""


class VectorWorld(Protocol):
    """One vector repository with the tenant's evidence index, and what reached its store."""

    @property
    def repository(self) -> VectorRepositoryPort:
        """The repository under test."""
        ...

    def store_calls(self) -> list[object]:
        """Return every call that reached the store since the world was set up."""
        ...


class FakeWorld:
    """``VectorWorld`` over an engine fake, whose store calls are its recorded reads.

    Args:
        fake_type: The engine fake, or a subclass of it, to run.
    """

    def __init__(self, fake_type: type[FakeVectorRepository] = FakeVectorRepository) -> None:
        self._fake = fake_type()

    @property
    def repository(self) -> VectorRepositoryPort:
        """The engine fake."""
        return self._fake  # type: ignore[return-value]  # structural double of the read methods

    def store_calls(self) -> list[object]:
        """Return the fake's recorded searches and accepted accesses."""
        return [
            *self._fake.dense_queries,
            *self._fake.sparse_queries,
            *self._fake.hybrid_queries,
            *self._fake.accesses,
        ]


class CountingRaw:
    """A raw Qdrant client that records the name of every attribute read on it.

    Args:
        raw: The real raw client.
        calls: List that receives each attribute name.
    """

    def __init__(self, raw: object, calls: list[object]) -> None:
        self._raw = raw
        self._calls = calls

    def __getattr__(self, name: str) -> object:
        """Record ``name`` and return the real client's attribute."""
        self._calls.append(name)
        return getattr(self._raw, name)


class CountingClient(QdrantDBClient):
    """A Qdrant database client whose raw client counts every call.

    Args:
        config: The Qdrant configuration the client connects with.
    """

    def __init__(self, config: QdrantVectorConfig) -> None:
        super().__init__(
            deployment=config.deployment,
            url=config.url,
            path=config.path,
            api_key=None,
            prefer_grpc=config.prefer_grpc,
            operation_timeout_seconds=config.operation_timeout_seconds,
        )
        self.calls: list[object] = []

    @property
    def raw(self) -> CountingRaw:
        """The connected raw client, wrapped so each call is recorded."""
        return CountingRaw(super().raw, self.calls)


class QdrantWorld:
    """``VectorWorld`` over ``QdrantVectorRepository``, counting calls to the raw client.

    One repository creates the index; the repository under test shares its client but not
    its cache of collection specs, so its first read must look the collection up in Qdrant.

    Args:
        config: Configuration of the Qdrant under test.
    """

    def __init__(self, config: QdrantVectorConfig) -> None:
        self._client = CountingClient(config)
        self._setup = QdrantVectorRepository(config, client=self._client)
        self._repository = QdrantVectorRepository(config, client=self._client)

    @property
    def repository(self) -> VectorRepositoryPort:
        """The Qdrant repository under test, with no collection spec cached."""
        return self._repository

    async def open(self) -> None:
        """Connect, create the tenant's evidence index, then forget the setup calls."""
        await self._setup.connect()
        spec = VectorProjectionPolicy(dimension=len(DENSE)).index(EVIDENCE_INDEX, tenant_id=TENANT)
        await self._setup.ensure_index(spec, context=CONTEXT)
        self._client.calls.clear()

    async def close(self) -> None:
        """Delete the evidence index and close the client."""
        await self._repository.delete_index(EVIDENCE_INDEX, context=CONTEXT)
        await self._repository.close()

    def store_calls(self) -> list[object]:
        """Return the raw client calls made since ``open``."""
        return list(self._client.calls)


FAKE_WORLDS: dict[str, type[FakeVectorRepository]] = {
    "fake": FakeVectorRepository,
    "mixed_fake": MixedVectorRepository,
    "topology_fake": TopologyVectors,
}
"""The engine fake and its subclasses that override how it answers, by world name."""


def qualified_name(repository_type: type) -> str:
    """Return ``module:Qualname`` of a class, the key the coverage gate scans for."""
    return f"{repository_type.__module__}:{repository_type.__qualname__}"


@pytest_asyncio.fixture(
    params=[
        *(pytest.param(name, marks=pytest.mark.unit) for name in FAKE_WORLDS),
        pytest.param(
            "embedded",
            marks=[
                pytest.mark.contract,
                pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
            ],
        ),
        pytest.param("server", marks=pytest.mark.integration),
    ]
)
async def world(request: pytest.FixtureRequest) -> AsyncIterator[VectorWorld]:
    """Yield the parametrized repository: a fake, an embedded Qdrant or a Qdrant server.

    The server parameter works in a fresh ``acl_<hex>`` namespace and deletes its index.
    """
    if request.param in FAKE_WORLDS:
        fake = FakeWorld(FAKE_WORLDS[request.param])
        assert qualified_name(type(fake.repository)) in VECTOR_CONTRACT_IMPLEMENTATIONS
        yield fake
        return
    match request.param:
        case "embedded":
            config = QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED)
        case "server":
            config = QdrantVectorConfig(
                url=request.getfixturevalue("acl_qdrant_url"),
                prefer_grpc=False,
                namespace_prefix=f"acl_{secrets.token_hex(6)}",
            )
        case other:
            raise ValueError(f"unknown vector world {other!r}")
    qdrant = QdrantWorld(config)
    assert qualified_name(type(qdrant.repository)) in VECTOR_CONTRACT_IMPLEMENTATIONS
    await qdrant.open()
    try:
        yield qdrant
    finally:
        await qdrant.close()


@pytest.mark.unit
def test_the_worlds_run_every_listed_implementation() -> None:
    """The fake and Qdrant worlds build exactly the listed classes.

    Mutant killed: a listed class that no world runs, which the coverage gate would trust.
    """
    embedded = QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED)
    fakes = {qualified_name(type(FakeWorld(fake).repository)) for fake in FAKE_WORLDS.values()}
    built = {*fakes, qualified_name(type(QdrantWorld(embedded).repository))}

    assert built == set(VECTOR_CONTRACT_IMPLEMENTATIONS)


async def _search(repository: VectorRepositoryPort, access: VectorAccess) -> object:
    """Run a dense search of the evidence index."""
    return await repository.search(
        VectorSearchQuery(index_name=EVIDENCE_INDEX, vector=DENSE), access=access, context=CONTEXT
    )


async def _sparse_search(repository: VectorRepositoryPort, access: VectorAccess) -> object:
    """Run a sparse search of the evidence index."""
    return await repository.sparse_search(
        SparseSearchQuery(index_name=EVIDENCE_INDEX, sparse_vector=SPARSE),
        access=access,
        context=CONTEXT,
    )


async def _hybrid_search(repository: VectorRepositoryPort, access: VectorAccess) -> object:
    """Run a hybrid search of the evidence index."""
    return await repository.hybrid_search(
        HybridSearchQuery(index_name=EVIDENCE_INDEX, vector=DENSE, sparse_vector=SPARSE),
        access=access,
        context=CONTEXT,
    )


async def _distinct_values(repository: VectorRepositoryPort, access: VectorAccess) -> object:
    """List the distinct source items of the evidence index."""
    return await repository.distinct_values(
        EVIDENCE_INDEX, "source_item_id", limit=10, access=access, context=CONTEXT
    )


READS = [
    pytest.param(_search, id="search"),
    pytest.param(_sparse_search, id="sparse_search"),
    pytest.param(_hybrid_search, id="hybrid_search"),
    pytest.param(_distinct_values, id="distinct_values"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", READS)
async def test_a_reader_scope_reaches_the_store(world: VectorWorld, read: Read) -> None:
    """A whole-tenant scope reads, and the read is seen, so an untouched store means something.

    Mutant killed: a store-call counter that records nothing, which would pass every refusal.
    """
    await read(world.repository, AccessScope.whole_tenant(TENANT))

    assert world.store_calls() != []


@pytest.mark.asyncio
@pytest.mark.parametrize("read", READS)
async def test_missing_scope_is_refused_and_the_store_untouched(
    world: VectorWorld, read: Read
) -> None:
    """A read without a scope is refused before any call reaches the store.

    Mutants killed: the fake or the adapter skipping ``require_vector_access``, or checking
    it after the collection lookup.
    """
    with pytest.raises(HarborAccessFilterRequiredError):
        await read(world.repository, None)  # type: ignore[arg-type]  # the refusal under test

    assert world.store_calls() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize(
    "access",
    [
        pytest.param(AccessScope.whole_tenant(OTHER_TENANT), id="other_tenant"),
        pytest.param(AccessScope.nothing(TENANT), id="nothing"),
    ],
)
async def test_other_tenant_and_nothing_scopes_are_refused(
    world: VectorWorld, read: Read, access: AccessScope
) -> None:
    """A scope of another tenant, or one that reaches nothing, is refused before the store.

    Mutants killed: the fake or the adapter skipping ``require_vector_access``.
    """
    with pytest.raises(HarborAccessFilterRequiredError):
        await read(world.repository, access)

    assert world.store_calls() == []
