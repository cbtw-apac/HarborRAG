"""Production composition for authoritative retrieval providers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from harborrag_adapters.models.embed import HarborEmbedClient, HarborEmbedClientConfig
from harborrag_adapters.models.rerank import HarborRerankClientConfig, HarborRerankingClient
from harborrag_adapters.models.runtime import ResourceOwnership
from harborrag_adapters.repositories.object_store import (
    ARTIFACT_BUCKET,
    ChunkArtifactReader,
    ImmutableArtifactReader,
)
from harborrag_core.ingestion import SparseEncoderProfile
from harborrag_core.observability.log_events import log_event
from harborrag_core.security.citation_links import object_store_hosts
from harborrag_engine.ingestion import BM25SparseEncoder
from harborrag_engine.retrieval.service.contextual import ContextualEvidenceSearch
from harborrag_engine.retrieval.service.contracts import RetrievalPolicy, RetrievalResources
from harborrag_engine.retrieval.service.entity_summary import EntitySummarySearch
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import AccessService

from ..composition.access import AccessResources, open_access_resources
from ..composition.resources import (
    build_ingestion_control,
    build_knowledge_graph,
    build_object_store,
    build_vector_repository,
    check_embedding_dimensions,
    embedding_dimensions,
)
from ..config.graph_build import GraphBuildConfig
from ..config.models import has_rerank_model
from ..config.settings import RuntimeSettings
from ..observability.model import IngestionTelemetry, build_model_telemetry
from ..topology.embedding_profile import build_contextual_profile

logger = logging.getLogger("harborrag.runtime.retrieval.composition")
_UNBOUND_METRICS_PORTS: set[int | None] = set()
"""Metrics ports this process already warned about; retrieval is connected per chat."""


async def connect_retrieval_service(
    settings: RuntimeSettings,
    *,
    access: AccessService | None = None,
) -> RuntimeRetrievalService:
    """Connect Postgres, MinIO, Qdrant, and FalkorDB as one owned resource set.

    Summary views are joined onto nodes only when summarization is enabled. A
    metrics port that cannot be bound leaves the service without its exporter.
    Without ``access``, the access store the checks read is opened here too, and
    closed with the rest, also when any of them fails to connect. A lent access
    service is used as it is, and its pool stays with its lender.

    Args:
        settings: Runtime settings the providers and the policy are built from.
        access: An access service the caller opened and keeps open for the service's
            life, so the process holds one access pool. ``None`` opens one here.

    Returns:
        The connected service, which closes every provider it opened.
    """
    settings = GraphBuildConfig.from_settings(settings).effective_settings(settings)
    embed_config = HarborEmbedClientConfig.from_file(settings.model_config_path)
    model = settings.embedding_model or embed_config.default_model
    if settings.embedding_dimensions:
        dimensions = settings.embedding_dimensions
        check_embedding_dimensions(embed_config, model, dimensions)
    else:
        dimensions = embedding_dimensions(embed_config, model)
    contextual_profile = build_contextual_profile(settings, embed_config)
    telemetry = IngestionTelemetry(
        metrics_port=settings.metrics_port,
        metrics_bind_address=settings.metrics_bind_address,
    )
    embed_client = HarborEmbedClient.from_config(
        embed_config,
        telemetry=build_model_telemetry(
            embed_config,
            langfuse_enabled=settings.langfuse_enabled,
        ),
        telemetry_ownership=ResourceOwnership.OWNED,
    )
    rerank_client = _rerank_client(settings)
    control = build_ingestion_control(settings)
    if settings.summary_processing_allowed:
        control.summaries.allow_shared_processing(
            settings.tenant_id, settings.summary_processing_revision
        )
    object_store = build_object_store(settings)
    vector_repository = build_vector_repository(settings)
    graph_repository = build_knowledge_graph(settings)
    connected: list[Callable[[], Awaitable[None]]] = []
    owned_access: AccessResources | None = None
    try:
        await _start_metrics_exporter(telemetry, settings.metrics_port)
        connected.append(telemetry.close)
        if access is None:
            owned_access = open_access_resources(settings)
            connected.append(owned_access.aclose)
            await owned_access.start()
            access = owned_access.service
        for resource in (
            control,
            object_store,
            vector_repository,
            graph_repository,
        ):
            await resource.connect()
            connected.append(resource.close)
        await object_store.validate_buckets((ARTIFACT_BUCKET,))
    except BaseException:
        await asyncio.gather(
            *(close() for close in reversed(connected)),
            embed_client.aclose(),
            *((rerank_client.aclose(),) if rerank_client is not None else ()),
            return_exceptions=True,
        )
        raise
    return RuntimeRetrievalService(
        resources=RetrievalResources(
            embed_client=embed_client,
            vector_repository=vector_repository,
            active_versions=control.document_versions,
            chunk_reader=ChunkArtifactReader(ImmutableArtifactReader(object_store)),
            sparse_encoder=BM25SparseEncoder(
                SparseEncoderProfile(
                    profile_id=settings.sparse_encoder_profile,
                    k=settings.sparse_k,
                    b=settings.sparse_b,
                    fixed_avg_len=settings.sparse_fixed_avg_len,
                )
            ),
            access=access,
            graph_repository=graph_repository,
            topology_repository=control.topology,
            summary_repository=(control.summaries if settings.topology_parent_enabled else None),
            contextual_search=ContextualEvidenceSearch(
                control.topology, vector_repository, contextual_profile
            ),
            entity_summary_search=(
                EntitySummarySearch(control.summaries, vector_repository, contextual_profile)
                if settings.summary_entity_index_enabled
                else None
            ),
            document_snapshots=control.document_versions,
            source_catalog=control.source_scans,
            rerank_client=rerank_client,
        ),
        policy=RetrievalPolicy(
            embedding_model=model,
            embedding_dimensions=dimensions,
            dense_weight=settings.retrieval_dense_weight,
            semantic_weight=settings.topology_retrieval_policy.semantic_weight,
            topology=settings.topology_retrieval_policy,
            over_fetch_factor=settings.retrieval_over_fetch_factor,
            object_store_hosts=object_store_hosts(
                settings.object_store_endpoint_url
                if settings.object_store_provider == "s3"
                else None
            ),
        ),
        close_resources=(
            control.close,
            object_store.close,
            vector_repository.close,
            graph_repository.close,
            embed_client.aclose,
            *((rerank_client.aclose,) if rerank_client is not None else ()),
            *((owned_access.aclose,) if owned_access is not None else ()),
            telemetry.close,
        ),
        telemetry=telemetry,
    )


async def _start_metrics_exporter(telemetry: IngestionTelemetry, port: int | None) -> None:
    """Start the metrics exporter, or warn once per port and go on without it.

    A port that cannot be bound, for example because the worker holds it, must not
    fail retrieval, and so every chat. The warning names the setting, not its value.
    """
    try:
        await telemetry.start()
    except OSError as error:
        if port in _UNBOUND_METRICS_PORTS:
            return
        _UNBOUND_METRICS_PORTS.add(port)
        log_event(
            logger,
            "retrieval.metrics_port_unavailable",
            level=logging.WARNING,
            hint=(
                "Retrieval runs without its metrics exporter; give this process a free "
                "HARBORRAG_METRICS_PORT, or leave it unset, to export its metrics."
            ),
            error=error,
        )


def _rerank_client(settings: RuntimeSettings) -> HarborRerankingClient | None:
    """Build the rerank client when the model catalog has a ``rerank`` section."""
    if not has_rerank_model(settings.model_config_path):
        return None
    config = HarborRerankClientConfig.from_file(settings.model_config_path)
    return HarborRerankingClient.from_config(
        config,
        telemetry=build_model_telemetry(config, langfuse_enabled=settings.langfuse_enabled),
        telemetry_ownership=ResourceOwnership.OWNED,
    )
