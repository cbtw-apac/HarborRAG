"""Retrieval composition connects, owns and closes every provider it opens."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock

import pytest

from harborrag_adapters.repositories.database.ingestion_control.source_scans import (
    SourceScanRepository,
)
from harborrag_core.contracts.reader import SourceListRequest
from harborrag_core.ingestion.source_catalog import ReadableSource, SourceCatalogQuery
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.schemas.ids import DocumentId, TenantId
from harborrag_core.security import AccessContext, AccessScope
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.topology.derived import ContextualIndexProfile
from harborrag_core.topology.retrieval_policy import TopologyRetrievalPolicy
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_runtime.application.composition.factories import AppServiceFactories
from harborrag_runtime.application.composition.resources import AppResources
from harborrag_runtime.composition import access as access_composition
from harborrag_runtime.composition.readers import open_reader_application
from harborrag_runtime.composition.resources import build_ingestion_control
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.retrieval import composition as retrieval_factory

pytestmark = pytest.mark.unit

_TENANT = TenantId("acme")


class _Resource:
    """A provider whose connect fails with ``connect_error``, if one is given.

    Args:
        connect_error: The error ``connect`` raises, or ``None`` to connect.
    """

    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self._connect_error = connect_error
        self.connect = AsyncMock(side_effect=self._connect)
        self.close = AsyncMock()

    async def _connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error


class _SourceCatalog:
    """A source catalog that lists nothing and keeps each query it gets."""

    def __init__(self) -> None:
        self.queries: list[SourceCatalogQuery] = []

    async def list_readable_sources(
        self, request: SourceCatalogQuery
    ) -> tuple[ReadableSource, ...]:
        """Keep ``request`` and list nothing."""
        self.queries.append(request)
        return ()


class _Control(_Resource):
    """The control database: its repositories are markers, and its catalog records queries."""

    def __init__(self) -> None:
        super().__init__()
        self.document_versions = object()
        self.topology = object()
        self.summaries = object()
        self.source_scans = _SourceCatalog()


class _ObjectStore(_Resource):
    """An object store whose bucket checks pass."""

    def __init__(self, *, connect_error: Exception | None = None) -> None:
        super().__init__(connect_error=connect_error)
        self.ensure_buckets = AsyncMock()
        self.validate_buckets = AsyncMock()


class _Telemetry:
    """Retrieval telemetry whose exporter starts and closes."""

    def __init__(self) -> None:
        self.start = AsyncMock()
        self.close = AsyncMock()


class _AccessResources:
    """Access resources whose service is a marker and whose pool opens and closes."""

    def __init__(self) -> None:
        self.service = object()
        self.start = AsyncMock()
        self.aclose = AsyncMock()


class _Providers(NamedTuple):
    """The stand-ins composition connects in place of each real provider.

    Attributes:
        embed: The embedding client.
        control: The control database.
        objects: The object store.
        vectors: The vector repository.
        graph: The knowledge graph.
        telemetry: The retrieval telemetry.
        access: The access resources ``open_access_resources`` returns.
    """

    embed: SimpleNamespace
    control: _Control
    objects: _ObjectStore
    vectors: _Resource
    graph: _Resource
    telemetry: _Telemetry
    access: _AccessResources


def _settings() -> RuntimeSettings:
    """Return settings that name every model and policy value composition reads."""
    return RuntimeSettings(
        model_config_path=Path("models.yaml"),
        embedding_model=None,
        embedding_dimensions=None,
        metrics_port=None,
        metrics_bind_address="127.0.0.1",
        langfuse_enabled=False,
        sparse_encoder_profile="bm25-v1",
        sparse_k=1.2,
        sparse_b=0.75,
        sparse_fixed_avg_len=128.0,
        retrieval_dense_weight=0.7,
        topology_retrieval_policy=TopologyRetrievalPolicy(),
    )


def _providers(
    monkeypatch: pytest.MonkeyPatch, *, graph_error: Exception | None = None
) -> _Providers:
    """Make composition build stand-ins, the graph failing to connect with ``graph_error``."""
    providers = _Providers(
        embed=SimpleNamespace(aclose=AsyncMock()),
        control=_Control(),
        objects=_ObjectStore(),
        vectors=_Resource(),
        graph=_Resource(connect_error=graph_error),
        telemetry=_Telemetry(),
        access=_AccessResources(),
    )
    embed_config = SimpleNamespace(default_model="embed-default")
    monkeypatch.setattr(
        retrieval_factory.HarborEmbedClientConfig,
        "from_file",
        Mock(return_value=embed_config),
    )
    monkeypatch.setattr(
        retrieval_factory.HarborEmbedClient,
        "from_config",
        Mock(return_value=providers.embed),
    )
    monkeypatch.setattr(retrieval_factory, "embedding_dimensions", Mock(return_value=32))
    monkeypatch.setattr(retrieval_factory, "has_rerank_model", Mock(return_value=False))
    monkeypatch.setattr(
        retrieval_factory,
        "build_contextual_profile",
        Mock(
            return_value=ContextualIndexProfile(
                model="embed-default", dimension=32, deployment_revision="pinned"
            )
        ),
    )
    monkeypatch.setattr(
        retrieval_factory, "build_ingestion_control", Mock(return_value=providers.control)
    )
    monkeypatch.setattr(
        retrieval_factory, "build_object_store", Mock(return_value=providers.objects)
    )
    monkeypatch.setattr(
        retrieval_factory, "build_vector_repository", Mock(return_value=providers.vectors)
    )
    monkeypatch.setattr(
        retrieval_factory, "build_knowledge_graph", Mock(return_value=providers.graph)
    )
    monkeypatch.setattr(
        retrieval_factory, "IngestionTelemetry", Mock(return_value=providers.telemetry)
    )
    monkeypatch.setattr(retrieval_factory, "build_model_telemetry", Mock(return_value=object()))
    monkeypatch.setattr(
        retrieval_factory, "open_access_resources", Mock(return_value=providers.access)
    )
    return providers


def _with_summarization(tmp_path: Path, *, enabled: bool) -> RuntimeSettings:
    """Return ``_settings`` with a graph build file that turns summarization on or off."""
    graph_build = tmp_path / "build.yaml"
    graph_build.write_text(f"summarization:\n  enabled: {str(enabled).lower()}\n", encoding="utf-8")
    return _settings().model_copy(update={"graph_build_config_path": graph_build})


def _access_opener() -> Mock:
    """Return the stand-in ``open_access_resources`` that ``_providers`` installed."""
    opener = retrieval_factory.open_access_resources
    assert isinstance(opener, Mock)
    return opener


def _lent_access_service() -> AccessService:
    """Return an access service over an empty in-memory store, as a lender would hold."""
    return AccessService(InMemoryAccessStore(), AccessServiceOptions(environment="dev"))


def _whole_tenant_request() -> SourceListRequest:
    """Return a request for the first two source scopes of a caller who reads the whole tenant."""
    access = AccessContext(
        principal_id="reader", tenant_id=_TENANT, scope=AccessScope.whole_tenant(_TENANT)
    )
    return SourceListRequest(access=access, limit=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("summarization", [True, False])
async def test_summary_views_are_wired_only_while_summarization_is_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, summarization: bool
) -> None:
    """The summary views reach retrieval only while summarization is enabled."""
    control = _providers(monkeypatch).control
    service_factory = Mock(return_value=object())
    monkeypatch.setattr(retrieval_factory, "RuntimeRetrievalService", service_factory)

    await retrieval_factory.connect_retrieval_service(
        _with_summarization(tmp_path, enabled=summarization)
    )

    resources = service_factory.call_args.kwargs["resources"]
    expected = control.summaries if summarization else None
    assert resources.summary_repository is expected


@pytest.mark.asyncio
async def test_retrieval_factory_connects_and_owns_every_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every provider is connected once, handed to retrieval and closed with it."""
    embed, control, objects, vectors, graph, telemetry, access = _providers(monkeypatch)
    service_factory = Mock(return_value=object())
    monkeypatch.setattr(
        retrieval_factory,
        "RuntimeRetrievalService",
        service_factory,
    )

    service = await retrieval_factory.connect_retrieval_service(
        _with_summarization(tmp_path, enabled=True)
    )

    assert service is service_factory.return_value
    assert all(resource.connect.await_count == 1 for resource in (control, objects, vectors, graph))
    objects.ensure_buckets.assert_not_awaited()
    objects.validate_buckets.assert_awaited_once_with((retrieval_factory.ARTIFACT_BUCKET,))
    resources = service_factory.call_args.kwargs["resources"]
    policy = service_factory.call_args.kwargs["policy"]
    assert resources.embed_client is embed
    assert resources.active_versions is control.document_versions
    assert resources.graph_repository is graph
    assert resources.topology_repository is control.topology
    assert resources.summary_repository is control.summaries
    assert resources.source_catalog is control.source_scans
    assert isinstance(resources.contextual_search, retrieval_factory.ContextualEvidenceSearch)
    assert policy.embedding_model == "embed-default"
    assert policy.embedding_dimensions == 32
    assert telemetry.start.await_count == 1
    assert resources.access is access.service
    assert access.start.await_count == 1
    close_resources = service_factory.call_args.kwargs["close_resources"]
    assert len(close_resources) == 7
    assert access.aclose in close_resources


@pytest.mark.asyncio
@pytest.mark.acl
async def test_retrieval_composition_passes_the_access_service_and_factor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The built service checks with the started access service and the configured factor.

    Mutants killed: the service handed an access service other than the one composition
    started and closes (the resources wrapper, or a second ``open_access_resources``
    call), and the policy built without ``over_fetch_factor`` (the default 3 instead of 5)
    or without the object store's host, whose links citations would then show.
    """
    monkeypatch.setenv("HARBORRAG_RETRIEVAL_OVER_FETCH_FACTOR", "5")
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_ENDPOINT_URL", "https://rustfs.example.test:9000")
    access = _providers(monkeypatch).access
    built = Mock(wraps=retrieval_factory.RuntimeRetrievalService)
    monkeypatch.setattr(retrieval_factory, "RuntimeRetrievalService", built)

    service = await retrieval_factory.connect_retrieval_service(
        _with_summarization(tmp_path, enabled=False)
    )

    _access_opener().assert_called_once()
    access.start.assert_awaited_once()
    assert service.access_service is access.service
    built_policy = built.call_args.kwargs["policy"]
    assert built_policy.over_fetch_factor == 5
    assert built_policy.object_store_hosts == {"rustfs.example.test"}


@pytest.mark.asyncio
async def test_a_deployment_without_s3_storage_refuses_no_host_for_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mutant killed: the endpoint's default, localhost, refused when no store runs there."""
    _providers(monkeypatch)
    built = Mock(wraps=retrieval_factory.RuntimeRetrievalService)
    monkeypatch.setattr(retrieval_factory, "RuntimeRetrievalService", built)
    settings = _with_summarization(tmp_path, enabled=False)

    await retrieval_factory.connect_retrieval_service(
        settings.model_copy(update={"object_store_provider": "filesystem"})
    )

    assert built.call_args.kwargs["policy"].object_store_hosts == frozenset()


@pytest.mark.asyncio
@pytest.mark.acl
async def test_retrieval_composition_checks_with_a_lent_access_service_it_does_not_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A lent access service runs retrieval's checks, and composition opens and closes no pool.

    Mutants killed: composition opening its own access pool beside the lent service, which
    puts a second pool and key cache in the process, and composition starting or closing a
    pool its lender still uses.
    """
    access = _providers(monkeypatch).access
    built = Mock(wraps=retrieval_factory.RuntimeRetrievalService)
    monkeypatch.setattr(retrieval_factory, "RuntimeRetrievalService", built)
    lent = _lent_access_service()

    service = await retrieval_factory.connect_retrieval_service(
        _with_summarization(tmp_path, enabled=False), access=lent
    )

    _access_opener().assert_not_called()
    access.start.assert_not_awaited()
    assert service.access_service is lent
    close_resources = built.call_args.kwargs["close_resources"]
    assert access.aclose not in close_resources
    assert len(close_resources) == 6


@pytest.mark.asyncio
@pytest.mark.acl
async def test_app_resources_search_with_the_access_service_they_are_lent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The API's search and chat check access through the service the key check uses.

    Mutant killed: the lent service dropped on the way to retrieval, so the API opens a
    second access pool and closes it itself.
    """
    access = _providers(monkeypatch).access
    settings = _with_summarization(tmp_path, enabled=False)
    resources = AppResources(settings, factories=AppServiceFactories())
    lent = _lent_access_service()

    resources.lend_access(lent)
    service = await resources.runtime_sdk()._retrieval_service()
    await resources.aclose()

    _access_opener().assert_not_called()
    access.aclose.assert_not_awaited()
    assert service.access_service is lent


@pytest.mark.asyncio
@pytest.mark.acl
async def test_app_resources_open_their_own_access_pool_when_lent_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A CLI process, which has no key check to share with, opens one pool and closes it.

    Mutant killed: retrieval left without an access service unless one is lent.
    """
    access = _providers(monkeypatch).access
    settings = _with_summarization(tmp_path, enabled=False)
    resources = AppResources(settings, factories=AppServiceFactories())

    await resources.runtime_sdk()._retrieval_service()
    await resources.aclose()

    _access_opener().assert_called_once()
    access.start.assert_awaited_once()
    access.aclose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.acl
@pytest.mark.parametrize("lent", [True, False], ids=["lent", "own"])
async def test_app_resources_look_up_documents_with_the_access_service_they_have(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lent: bool
) -> None:
    """A lent access service looks documents up alone; without one, retrieval's does.

    The API lends one, so reading a session's history after a restart needs no Qdrant, graph
    or object store.

    Mutants killed: the lookup always made through retrieval, so a history read fails while
    a search store is down; a process that was lent no service left without a lookup.
    """
    providers = _providers(monkeypatch)
    resources = AppResources(
        _with_summarization(tmp_path, enabled=False), factories=AppServiceFactories()
    )
    service = Mock(spec=AccessService)
    document_id, scope = DocumentId("document-1"), AccessScope.whole_tenant(_TENANT)
    service.readable_documents.return_value = frozenset({document_id})
    if lent:
        resources.lend_access(service)
    else:
        providers.access.service = service

    readable = await resources.readable_documents(scope, {document_id})
    await resources.aclose()

    assert readable == {document_id}
    service.readable_documents.assert_awaited_once_with(scope, {document_id})
    assert providers.vectors.connect.await_count == (0 if lent else 1)


@pytest.mark.asyncio
@pytest.mark.acl
async def test_app_resources_open_no_store_to_look_up_no_documents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without a lent access service too, looking up no documents opens no search store.

    Mutant killed: the retrieval service opened first, so a page of history that cites
    nothing fails while Qdrant or the graph store is down.
    """
    providers = _providers(monkeypatch)
    providers.access.service = Mock(spec=AccessService)
    resources = AppResources(
        _with_summarization(tmp_path, enabled=False), factories=AppServiceFactories()
    )

    readable = await resources.readable_documents(AccessScope.whole_tenant(_TENANT), frozenset())
    await resources.aclose()

    providers.vectors.connect.assert_not_awaited()
    assert readable == frozenset()


@pytest.mark.acl
def test_app_resources_refuse_an_access_service_lent_too_late(tmp_path: Path) -> None:
    """Lending after the SDK is built raises, as the SDK would open a second pool in silence."""
    resources = AppResources(
        _with_summarization(tmp_path, enabled=False), factories=AppServiceFactories()
    )
    resources.runtime_sdk()

    with pytest.raises(HarborInvariantError):
        resources.lend_access(_lent_access_service())


@pytest.mark.asyncio
@pytest.mark.acl
async def test_reader_application_opens_one_access_pool_for_keys_and_retrieval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The MCP reader application checks keys and retrieval on the one access pool it opens.

    Mutant killed: retrieval connected without the application's access service, so the MCP
    process opens a second access pool, with its own key cache and login check, for the
    final check.
    """
    access = _providers(monkeypatch).access
    opened = _access_opener()
    monkeypatch.setattr(access_composition, "open_access_resources", opened)
    built = Mock(wraps=retrieval_factory.RuntimeRetrievalService)
    monkeypatch.setattr(retrieval_factory, "RuntimeRetrievalService", built)
    application = open_reader_application(_with_summarization(tmp_path, enabled=False))

    await application.start()
    await application.aclose()

    opened.assert_called_once()
    access.start.assert_awaited_once()
    access.aclose.assert_awaited_once()
    assert built.call_args.kwargs["resources"].access is application.access


@pytest.mark.asyncio
async def test_composed_reader_lists_sources_from_the_control_database_sql_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The composed reader asks the production control database's SQL catalog for sources.

    Mutants killed: the catalog left out of the composed resources, so ``list_sources``
    answers that no catalog is configured, and a catalog other than the control database's
    handed to the reader.
    """
    settings = _with_summarization(tmp_path, enabled=False)
    control = build_ingestion_control(settings)
    _providers(monkeypatch)
    monkeypatch.setattr(retrieval_factory, "build_ingestion_control", Mock(return_value=control))
    monkeypatch.setattr(control, "connect", AsyncMock())
    monkeypatch.setattr(control, "close", AsyncMock())
    listed = AsyncMock(return_value=())
    monkeypatch.setattr(control.source_scans, "list_readable_sources", listed)

    service = await retrieval_factory.connect_retrieval_service(settings)
    page = await service.list_readable_sources(_whole_tenant_request())

    assert type(control.source_scans) is SourceScanRepository
    assert page.sources == ()
    listed.assert_awaited_once()
    assert listed.await_args is not None
    (query,) = listed.await_args.args
    assert (query.tenant_id, query.access.scope, query.limit) == (
        _TENANT,
        AccessScope.whole_tenant(_TENANT),
        3,
    )


@pytest.mark.asyncio
async def test_retrieval_factory_closes_connected_resources_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider that fails to connect closes every one already connected, access included."""
    embed, control, objects, vectors, graph, telemetry, access = _providers(
        monkeypatch,
        graph_error=ConnectionError("graph unavailable"),
    )

    with pytest.raises(ConnectionError, match="graph unavailable"):
        await retrieval_factory.connect_retrieval_service(_settings())

    assert graph.close.await_count == 0
    assert vectors.close.await_count == 1
    assert objects.close.await_count == 1
    assert control.close.await_count == 1
    assert embed.aclose.await_count == 1
    assert telemetry.close.await_count == 1
    assert access.aclose.await_count == 1


def _rerank_provider(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Make composition find a rerank model and build a stand-in rerank client for it."""
    rerank = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(retrieval_factory, "has_rerank_model", Mock(return_value=True))
    monkeypatch.setattr(
        retrieval_factory.HarborRerankClientConfig, "from_file", Mock(return_value=object())
    )
    monkeypatch.setattr(
        retrieval_factory.HarborRerankingClient, "from_config", Mock(return_value=rerank)
    )
    return rerank


@pytest.mark.asyncio
async def test_retrieval_factory_owns_the_rerank_client_when_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A configured rerank client is handed to retrieval and closed with it."""
    _providers(monkeypatch)
    rerank = _rerank_provider(monkeypatch)
    service_factory = Mock(return_value=object())
    monkeypatch.setattr(retrieval_factory, "RuntimeRetrievalService", service_factory)

    await retrieval_factory.connect_retrieval_service(_with_summarization(tmp_path, enabled=True))

    assert service_factory.call_args.kwargs["resources"].rerank_client is rerank
    assert rerank.aclose in service_factory.call_args.kwargs["close_resources"]


@pytest.mark.asyncio
async def test_retrieval_factory_closes_the_rerank_client_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider that fails to connect closes the rerank client too."""
    _providers(monkeypatch, graph_error=ConnectionError("graph unavailable"))
    rerank = _rerank_provider(monkeypatch)

    with pytest.raises(ConnectionError, match="graph unavailable"):
        await retrieval_factory.connect_retrieval_service(_settings())

    rerank.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_reader_bucket_validation_failure_closes_all_connected_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing reader bucket closes every connected provider, access included."""
    embed, control, objects, vectors, graph, telemetry, access = _providers(monkeypatch)
    objects.validate_buckets.side_effect = RuntimeError("required reader bucket unavailable")

    with pytest.raises(RuntimeError, match="required reader bucket unavailable"):
        await retrieval_factory.connect_retrieval_service(_settings())

    objects.ensure_buckets.assert_not_awaited()
    for resource in (control, objects, vectors, graph):
        resource.close.assert_awaited_once()
    embed.aclose.assert_awaited_once()
    telemetry.close.assert_awaited_once()
    access.aclose.assert_awaited_once()
