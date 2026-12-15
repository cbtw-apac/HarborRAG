"""Retrieval composition connects, owns and closes every provider it opens."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harborrag_core.topology.derived import ContextualIndexProfile
from harborrag_core.topology.retrieval_policy import TopologyRetrievalPolicy
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.retrieval import composition as retrieval_factory

pytestmark = pytest.mark.unit


class _Resource:
    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self._connect_error = connect_error
        self.connect = AsyncMock(side_effect=self._connect)
        self.close = AsyncMock()

    async def _connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error


class _ObjectStore(_Resource):
    def __init__(self, *, connect_error: Exception | None = None) -> None:
        super().__init__(connect_error=connect_error)
        self.ensure_buckets = AsyncMock()
        self.validate_buckets = AsyncMock()


class _Telemetry:
    def __init__(self) -> None:
        self.start = AsyncMock()
        self.close = AsyncMock()


class _AccessResources:
    def __init__(self) -> None:
        self.service = object()
        self.start = AsyncMock()
        self.aclose = AsyncMock()


def _settings() -> RuntimeSettings:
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


def _providers(monkeypatch, *, graph_error: Exception | None = None):
    embed = SimpleNamespace(aclose=AsyncMock())
    control = _Resource()
    control.document_versions = object()
    control.topology = object()
    control.summaries = object()
    objects = _ObjectStore()
    vectors = _Resource()
    graph = _Resource(connect_error=graph_error)
    telemetry = _Telemetry()
    access = _AccessResources()
    embed_config = SimpleNamespace(default_model="embed-default")
    monkeypatch.setattr(
        retrieval_factory.HarborEmbedClientConfig,
        "from_file",
        Mock(return_value=embed_config),
    )
    monkeypatch.setattr(
        retrieval_factory.HarborEmbedClient,
        "from_config",
        Mock(return_value=embed),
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
        retrieval_factory,
        "build_ingestion_control",
        Mock(return_value=control),
    )
    monkeypatch.setattr(
        retrieval_factory,
        "build_object_store",
        Mock(return_value=objects),
    )
    monkeypatch.setattr(
        retrieval_factory,
        "build_vector_repository",
        Mock(return_value=vectors),
    )
    monkeypatch.setattr(
        retrieval_factory,
        "build_knowledge_graph",
        Mock(return_value=graph),
    )
    monkeypatch.setattr(
        retrieval_factory,
        "IngestionTelemetry",
        Mock(return_value=telemetry),
    )
    monkeypatch.setattr(
        retrieval_factory,
        "build_model_telemetry",
        Mock(return_value=object()),
    )
    monkeypatch.setattr(retrieval_factory, "open_access_resources", Mock(return_value=access))
    return embed, control, objects, vectors, graph, telemetry, access


def _with_summarization(tmp_path: Path, *, enabled: bool) -> RuntimeSettings:
    graph_build = tmp_path / "build.yaml"
    graph_build.write_text(f"summarization:\n  enabled: {str(enabled).lower()}\n", encoding="utf-8")
    return _settings().model_copy(update={"graph_build_config_path": graph_build})


@pytest.mark.asyncio
@pytest.mark.parametrize("summarization", [True, False])
async def test_summary_views_are_wired_only_while_summarization_is_on(
    monkeypatch, tmp_path: Path, *, summarization: bool
) -> None:
    """The summary views reach retrieval only while summarization is enabled."""
    _, control, *_ = _providers(monkeypatch)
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
    monkeypatch, tmp_path: Path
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
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_ENDPOINT_URL", "https://minio.example.test:9000")
    *_, access = _providers(monkeypatch)
    built = Mock(wraps=retrieval_factory.RuntimeRetrievalService)
    monkeypatch.setattr(retrieval_factory, "RuntimeRetrievalService", built)

    service = await retrieval_factory.connect_retrieval_service(
        _with_summarization(tmp_path, enabled=False)
    )

    retrieval_factory.open_access_resources.assert_called_once()
    access.start.assert_awaited_once()
    assert service.access_service is access.service
    built_policy = built.call_args.kwargs["policy"]
    assert built_policy.over_fetch_factor == 5
    assert built_policy.object_store_hosts == {"minio.example.test"}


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
async def test_retrieval_factory_closes_connected_resources_after_failure(
    monkeypatch,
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


def _rerank_provider(monkeypatch) -> SimpleNamespace:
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
    monkeypatch, tmp_path: Path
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
async def test_retrieval_factory_closes_the_rerank_client_after_failure(monkeypatch) -> None:
    """A provider that fails to connect closes the rerank client too."""
    _providers(monkeypatch, graph_error=ConnectionError("graph unavailable"))
    rerank = _rerank_provider(monkeypatch)

    with pytest.raises(ConnectionError, match="graph unavailable"):
        await retrieval_factory.connect_retrieval_service(_settings())

    rerank.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_reader_bucket_validation_failure_closes_all_connected_resources(
    monkeypatch,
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
