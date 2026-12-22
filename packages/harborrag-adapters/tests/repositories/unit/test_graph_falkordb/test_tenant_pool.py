"""Trusted tenant graph selection, least-privilege reads and bounded lifetimes."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr, ValidationError

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_adapters.repositories.graph.falkordb.tenant_pool import (
    ConfiguredGraphClientFactory,
    TenantGraphClientPool,
    TenantGraphRegistry,
)
from harborrag_adapters.repositories.graph.falkordb.topology import FalkorTopologyRepository
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_core.storage import StorageOperationContext

from .fakes import FakeFalkorDBClient, FakeQueryResult, HeaderItem

pytestmark = pytest.mark.unit


class FakeFactory:
    """A client factory that records each client it creates.

    Attributes:
        created: Each created client, with its graph name and whether it reads only.
    """

    created: list[tuple[str, bool, FakeFalkorDBClient]]

    def __init__(self) -> None:
        self.created = []

    def create(self, graph_name: str, *, readonly: bool) -> FakeFalkorDBClient:
        """Create and record a fake client for ``graph_name``."""
        client = FakeFalkorDBClient()
        self.created.append((graph_name, readonly, client))
        return client


def configuration(**kwargs: object) -> FalkorDBGraphConfig:
    """Return a graph configuration with one physical graph per tenant."""
    return FalkorDBGraphConfig(tenant_isolation=True, **kwargs)


def context(tenant: str = "tenant-a") -> StorageOperationContext:
    """Return the trusted system context of ``tenant``."""
    return StorageOperationContext.system(tenant)


def test_registry_names_graphs_after_the_trusted_tenant_like_vector_collections() -> None:
    """Each tenant's graph carries the tenant in its name, and the prefix must be safe."""
    registry = TenantGraphRegistry("harbor")
    assert registry.graph_for(context()) == "harbor_tenant-a"
    assert registry.graph_for(context("tenant-b")) == "harbor_tenant-b"
    with pytest.raises(ValidationError):
        configuration(tenant_graph_prefix="graph) DETACH DELETE n")


@pytest.mark.parametrize("tenant", ["tenant a", "-tenant", "tenant`a", "t" * 129])
def test_registry_rejects_tenants_outside_the_shared_projection_charset(tenant: str) -> None:
    """The registry keeps its own charset check for every tenant it is handed.

    The access values refuse a tenant with whitespace or longer than 128 characters before
    a graph can be named, so the context is built unchecked to reach the registry's check.
    """
    unchecked = StorageOperationContext.model_construct(
        access=AccessContext.model_construct(principal_id="p", tenant_id=TenantId(tenant))
    )

    with pytest.raises(ValueError, match="trusted tenant"):
        TenantGraphRegistry("harbor").graph_for(unchecked)


@pytest.mark.asyncio
async def test_read_connection_never_provisions_and_writer_is_separate() -> None:
    """A read gets a read-only client that provisions nothing; a write gets its own client.

    After ``connect`` only the throwaway startup probe exists, closed and never cached.
    """
    factory = FakeFactory()
    provisioner = AsyncMock()
    pool = TenantGraphClientPool(configuration(), provisioner=provisioner, factory=factory)
    await pool.connect()
    assert [(readonly, client.connected) for _, readonly, client in factory.created] == [
        (False, False)
    ]
    factory.created.clear()
    reader = await pool.database_for(context())
    assert factory.created[0][1] is True
    provisioner.assert_not_called()
    writer = await pool.database_for(context(), write=True)
    assert writer is not reader and factory.created[1][1] is False
    provisioner.assert_awaited_once_with(writer)
    assert factory.created[0][0] == factory.created[1][0]
    assert await pool.database_for(context()) is reader
    assert await pool.database_for(context(), write=True) is writer
    await pool.close()
    assert all(not client.connected for _, _, client in factory.created)


@pytest.mark.asyncio
async def test_pool_capacity_does_not_evict_active_connections() -> None:
    """A full pool refuses a new tenant instead of closing a client in use."""
    factory = FakeFactory()
    pool = TenantGraphClientPool(
        configuration(max_cached_tenants=1), provisioner=AsyncMock(), factory=factory
    )
    first = await pool.database_for(context())
    with pytest.raises(RuntimeError, match="capacity"):
        await pool.database_for(context("tenant-b"))
    assert first.connected
    await pool.database_for(context(), write=True)
    assert len(factory.created) == 2
    await pool.close()
    await pool.close()
    with pytest.raises(RuntimeError, match="closed"):
        await pool.database_for(context())


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_isolation", [False, True])
async def test_pool_retries_failed_close_without_reopening(*, tenant_isolation: bool) -> None:
    """A close that fails leaves the pool closed, and a later close retries only the failure."""
    factory = FakeFactory()
    pool = TenantGraphClientPool(
        FalkorDBGraphConfig(tenant_isolation=tenant_isolation),
        provisioner=AsyncMock(),
        factory=factory,
    )
    await pool.connect()
    first = await pool.database_for(context())
    first.close = AsyncMock(side_effect=[OSError("close failed"), None])
    if tenant_isolation:
        second = await pool.database_for(context("tenant-b"))
        second.close = AsyncMock()

    with pytest.raises(OSError, match="close failed"):
        await pool.close()
    with pytest.raises(RuntimeError, match="closed"):
        await pool.database_for(context())
    with pytest.raises(RuntimeError, match="closed"):
        await pool.connect()

    await pool.close()
    await pool.close()

    assert first.close.await_count == 2
    if tenant_isolation:
        second.close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_concurrent_resolution_constructs_and_provisions_only_one_writer() -> None:
    """Twenty concurrent writes to one tenant share one client, provisioned once."""
    factory = FakeFactory()
    provisioner = AsyncMock()
    pool = TenantGraphClientPool(configuration(), provisioner=provisioner, factory=factory)
    clients = await asyncio.gather(*(pool.database_for(context(), write=True) for _ in range(20)))
    assert len({id(client) for client in clients}) == 1
    provisioner.assert_awaited_once()
    await pool.close()


@pytest.mark.asyncio
async def test_failed_provision_is_closed_and_not_cached() -> None:
    """A writer whose provisioning fails is closed, and the next read gets a new client."""
    factory = FakeFactory()
    pool = TenantGraphClientPool(
        configuration(),
        provisioner=AsyncMock(side_effect=RuntimeError("DDL failed")),
        factory=factory,
    )
    with pytest.raises(RuntimeError, match="DDL failed"):
        await pool.database_for(context(), write=True)
    assert not factory.created[0][2].connected
    reader = await pool.database_for(context())
    assert reader.connected and len(factory.created) == 2
    await pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repository_type", [FalkorKnowledgeGraphRepository, FalkorTopologyRepository]
)
async def test_both_repositories_use_distinct_physical_graphs_for_tenants(
    repository_type: type[FalkorKnowledgeGraphRepository] | type[FalkorTopologyRepository],
) -> None:
    """Both graph repositories read each tenant from its own graph, writing nothing."""
    factory = FakeFactory()
    graph = repository_type(configuration(), client_factory=factory)
    await graph.connect(provision=False)
    first = await graph.database_for(context())
    second = await graph.database_for(context("tenant-b"))
    assert first is not second
    assert factory.created[0][0] != factory.created[1][0]
    assert not first.write_calls and not second.write_calls
    assert not first.constraint_calls and not second.constraint_calls
    await graph.close()


@pytest.mark.asyncio
async def test_knowledge_counts_use_reader_and_tenant_parameters_only() -> None:
    """Projection counts run on the read-only client and pass the tenant as a parameter."""
    factory = FakeFactory()
    graph = FalkorKnowledgeGraphRepository(configuration(), client_factory=factory)
    reader = await graph.database_for(context())
    reader.read_results = [FakeQueryResult([HeaderItem("item_count")], [[1]]) for _ in range(2)]
    assert await graph.tenant_projection_counts(context=context()) == (1, 1)
    assert len(reader.read_calls) == 2 and not reader.write_calls
    assert all(parameters["tenant_id"] == "tenant-a" for _, parameters in reader.read_calls)


def test_unscoped_injected_client_cannot_bypass_isolated_routing() -> None:
    """One injected client cannot stand in for every tenant's graph."""
    with pytest.raises(ValueError, match="tenant-aware"):
        FalkorKnowledgeGraphRepository(configuration(), client=FakeFalkorDBClient())


def test_factory_uses_separate_reader_credentials_without_writer_password_fallback() -> None:
    """The read-only client signs in with the reader's credentials, never the writer's."""
    factory = ConfiguredGraphClientFactory(
        configuration(
            username="indexer",
            password=SecretStr("index-password"),
            read_username="reader",
            read_password=SecretStr("read-password"),
        )
    )
    reader = factory.create("trusted_graph", readonly=True)
    writer = factory.create("trusted_graph", readonly=False)
    assert reader._connection["username"] == "reader"
    assert reader._connection["password"] == "read-password"
    assert writer._connection["username"] == "indexer"
    assert writer._connection["password"] == "index-password"


class _UnreachableFactory:
    """A client factory whose clients cannot connect.

    Attributes:
        clients: Each created client.
    """

    clients: list[FakeFalkorDBClient]

    def __init__(self) -> None:
        self.clients = []

    def create(self, graph_name: str, *, readonly: bool) -> FakeFalkorDBClient:
        """Create a client whose ``connect`` raises ``ConnectionError``."""
        del graph_name, readonly
        client = FakeFalkorDBClient()
        client.connect = AsyncMock(side_effect=ConnectionError("down"))
        client.close = AsyncMock()
        self.clients.append(client)
        return client


@pytest.mark.asyncio
async def test_pool_connect_pings_once_under_tenant_isolation() -> None:
    """Under tenant isolation, ``connect`` probes once and closes the probe when it fails."""
    factory = _UnreachableFactory()
    pool = TenantGraphClientPool(configuration(), provisioner=AsyncMock(), factory=factory)

    with pytest.raises(ConnectionError, match="down"):
        await pool.connect()

    assert len(factory.clients) == 1
    factory.clients[0].close.assert_awaited_once_with()
    assert not pool._clients


@pytest.mark.asyncio
async def test_pool_connect_keeps_the_connect_error_when_the_probe_close_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The connect error is raised, and the probe's close failure is logged by type only.

    Only the type is logged, because the driver's text may carry connection details.
    """
    factory = _UnreachableFactory()
    pool = TenantGraphClientPool(configuration(), provisioner=AsyncMock(), factory=factory)
    original = factory.create
    factory.create = lambda graph_name, *, readonly: _failing_close(
        original(graph_name, readonly=readonly)
    )

    with caplog.at_level("WARNING"), pytest.raises(ConnectionError, match="down"):
        await pool.connect()

    factory.clients[0].close.assert_awaited_once_with()
    assert "OSError" in caplog.text and "u:hunter2" not in caplog.text


@pytest.mark.asyncio
async def test_pool_connect_still_raises_a_close_failure_after_a_good_probe() -> None:
    """A probe that connected but fails to close still fails ``connect``."""
    factory = FakeFactory()
    pool = TenantGraphClientPool(configuration(), provisioner=AsyncMock(), factory=factory)
    original = factory.create
    factory.create = lambda graph_name, *, readonly: _failing_close(
        original(graph_name, readonly=readonly)
    )

    with pytest.raises(OSError, match="u:hunter2"):
        await pool.connect()


def _failing_close(client: FakeFalkorDBClient) -> FakeFalkorDBClient:
    """Return ``client`` with a ``close`` that raises an error naming a credential."""
    client.close = AsyncMock(side_effect=OSError("close failed for u:hunter2"))
    return client
