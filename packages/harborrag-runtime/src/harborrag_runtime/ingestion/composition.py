"""Runtime resource ownership and public composition entry point.

Startup and shutdown logs and errors name a resource by its label and an error by its
type, never by a driver's text, which can carry credentials. ``_START_HINTS`` is the
fallback fix hint per resource for runtimes built without ``resource_hints`` (tests,
embedders).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from harborrag_adapters.connectors.harbor_connector import HarborConnector
from harborrag_adapters.connectors.rate_limiting import ConnectorRateLimiter
from harborrag_adapters.models.embed import HarborEmbedClient
from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_adapters.repositories.object_store import ARTIFACT_BUCKET, RAW_BUCKET
from harborrag_core.ingestion import ProcessingProfile
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_core.ports import KnowledgeGraphRepositoryPort
from harborrag_core.ports.storage import ObjectStorePort, VectorRepositoryPort
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupService
from harborrag_engine.ingestion.maintenance.reindex import DocumentReindexService
from harborrag_engine.ingestion.release.pipeline import DocumentStagePipeline
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_runtime.composition.connection_stores import ConnectionStores
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.errors import RuntimeConnectionError

from .connections import (
    ConnectionHealth,
    ConnectionResolver,
    ConnectorPool,
    SourceLabelResolver,
)
from .maintenance.relation_repair import GraphRelationRepairService
from .maintenance.retention import RetiredVersionPurgeService
from .observability import IngestionTelemetry
from .source.plan import SourcePlanRepository
from .source.service import SourceIngestionService

if TYPE_CHECKING:
    from harborrag_engine.ingestion import ChunkingConfig, ChunkStrategy
    from harborrag_engine.ingestion.normalizers.builder import SourceDocumentNormalizerBuilder
    from harborrag_runtime.config_store import CachedConfigProvider

logger = logging.getLogger("harborrag.runtime.ingestion.composition")

_FALLBACK_TARGETS = {
    "control": "the control database",
    "object_store": "the object store",
    "vector": "the vector store",
    "graph": "the graph store",
}
_START_HINTS = {
    "control": "check HARBORRAG_CONTROL_DB_URL",
    "object_store": "check HARBORRAG_OBJECT_STORE_* credentials and that RustFS is running",
    "vector": (
        "start Qdrant, check HARBORRAG_QDRANT_GRPC_PORT, or set "
        "HARBORRAG_QDRANT_PREFER_GRPC=false to use HTTP"
    ),
    "graph": "start FalkorDB",
}


@dataclass(slots=True)
class IngestionRuntime:
    """Own connected providers and production ingestion application services.

    Attributes:
        connector_pool: Per-run connectors built on first use.
        processing: Processing profile new versions are built with.
        control: Ingestion control-plane database.
        documents: Document release service.
        stages: Ordered document stage pipeline.
        sources: Source ingestion service.
        relations: Graph relation repair service.
        cleanup: Projection cleanup service.
        reindex: Connector-free reindex service.
        source_plans: Repository of source ingestion plans.
        object_store: Object store holding artifacts.
        vector_repository: Vector store repository.
        graph_repository: Knowledge graph repository.
        embed_client: Embedding client.
        connector_rate_limiter: Limiter shared by the connectors.
        telemetry: Ingestion metrics.
        connection_health: Health of the configured connections.
        connection_resolver: Resolves connection snapshots for a run.
        source_labels: Resolves a connection's access labels; the same resolver
            ``connection_resolver`` uses. ``None`` on a runtime built without a
            connection store.
        connection_stores: Stores behind connection records.
        retention: Retired-version purge; ``None`` keeps hand-built runtimes (tests,
            embedders) free of the purge.
        resource_targets: Safe display string per resource label; read only on the failure
            path.
        resource_hints: What to check per resource label for the configured providers; read
            only on the failure path.
        config: Cached runtime configuration provider.
    """

    connector_pool: ConnectorPool
    processing: ProcessingProfile
    control: IngestionControlPlaneDatabase
    documents: DocumentReleaseService
    stages: DocumentStagePipeline
    sources: SourceIngestionService
    relations: GraphRelationRepairService
    cleanup: ProjectionCleanupService
    reindex: DocumentReindexService
    source_plans: SourcePlanRepository
    object_store: ObjectStorePort
    vector_repository: VectorRepositoryPort
    graph_repository: KnowledgeGraphRepositoryPort
    embed_client: HarborEmbedClient
    connector_rate_limiter: ConnectorRateLimiter
    telemetry: IngestionTelemetry
    connection_health: ConnectionHealth = field(default_factory=lambda: ConnectionHealth(None))
    connection_resolver: ConnectionResolver | None = None
    source_labels: SourceLabelResolver | None = None
    connection_stores: ConnectionStores | None = None
    retention: RetiredVersionPurgeService | None = None
    resource_targets: Mapping[str, str] = field(default_factory=dict)
    resource_hints: Mapping[str, str] = field(default_factory=dict)
    config: CachedConfigProvider | None = None
    chunking_config: ChunkingConfig | None = None
    chunking_strategies: tuple[ChunkStrategy, ...] = ()
    _started: bool = field(default=False, init=False)

    async def start(self) -> None:
        """Connect shared infrastructure only; connectors are built per run on first use."""
        if self._started:
            log_event(
                logger,
                "ingestion.runtime_start_skipped",
                level=logging.DEBUG,
                reason="already_started",
            )
            return
        connected: list[Callable[[], Awaitable[None]]] = []
        try:
            await self.telemetry.start()
            connected.append(self.telemetry.close)
            for label, resource in (
                ("control", self.control),
                ("object_store", self.object_store),
                ("vector", self.vector_repository),
                ("graph", self.graph_repository),
            ):
                try:
                    await resource.connect()
                except Exception as error:
                    raise self._unreachable(label, error) from error
                connected.append(resource.close)
            try:
                await self.object_store.ensure_buckets((RAW_BUCKET, ARTIFACT_BUCKET))
            except Exception as error:
                raise self._unreachable("object_store", error) from error
            config = getattr(self, "config", None)
            if config is not None:
                await config.start()
                connected.append(config.aclose)
        except BaseException as error:
            log_failure(
                logger,
                "ingestion.runtime_start_failed",
                error,
                FailureKind.CLASSIFIED,
                connected_resources_count=len(connected),
            )
            await asyncio.gather(
                *(close() for close in reversed(connected)),
                asyncio.to_thread(self.connector_rate_limiter.close),
                self.embed_client.aclose(),
                return_exceptions=True,
            )
            raise
        self._started = True
        log_event(logger, "ingestion.runtime_started", resources_count=len(connected))

    def _unreachable(self, label: str, error: Exception) -> RuntimeConnectionError:
        """Log an unreachable resource and build its error from authored text only.

        The driver's text may carry credentials, so neither the log nor the error holds it.
        """
        targets = getattr(self, "resource_targets", None) or {}
        target = targets.get(label) or _FALLBACK_TARGETS[label]
        hints = getattr(self, "resource_hints", None) or {}
        hint = hints.get(label) or _START_HINTS[label]
        log_failure(
            logger,
            "ingestion.runtime_resource_unreachable",
            error,
            FailureKind.CLASSIFIED,
            resource_kind=label,
        )
        return RuntimeConnectionError(f"Could not connect to or initialise {target}; {hint}")

    async def _close_config(self) -> None:
        """Stop the cached configuration provider, when the runtime has one."""
        config = getattr(self, "config", None)
        if config is not None:
            await config.aclose()

    async def close(self) -> None:
        """Close every owned resource, then mark the runtime not started.

        On failure the runtime stays started and retryable: repository and connector close
        contracts are idempotent, so a later close attempt can converge the resources whose
        first close failed.

        Raises:
            BaseExceptionGroup: One or more resources failed to close.
        """
        if not self._started:
            await asyncio.gather(
                self._close_config(),
                asyncio.to_thread(self.connector_rate_limiter.close),
                self.embed_client.aclose(),
                self.telemetry.close(),
                self._close_connection_stores(),
            )
            log_event(logger, "ingestion.runtime_closed_unstarted", level=logging.DEBUG)
            return
        outcomes = await asyncio.gather(
            self._close_config(),
            self.connector_pool.aclose(),
            self._close_connection_stores(),
            self.graph_repository.close(),
            self.vector_repository.close(),
            self.object_store.close(),
            self.control.close(),
            asyncio.to_thread(self.connector_rate_limiter.close),
            self.embed_client.aclose(),
            self.telemetry.close(),
            return_exceptions=True,
        )
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        if failures:
            log_event(
                logger,
                "ingestion.runtime_close_failed",
                level=logging.ERROR,
                failures_count=len(failures),
                error_type=",".join(sorted({type(error).__name__ for error in failures})),
            )
            raise BaseExceptionGroup("ingestion runtime shutdown failed", failures)
        self._started = False
        log_event(logger, "ingestion.runtime_closed")

    async def connector(
        self,
        *,
        tenant_id: str,
        task_id: str,
        configuration_fingerprint: str,
        run_settings: RunSettings | None = None,
    ) -> HarborConnector:
        """Return the run's connector, built from the snapshot the run started with.

        Args:
            tenant_id: Tenant of the run.
            task_id: The run; every activity of one run shares its connector.
            configuration_fingerprint: Fingerprint of the run's connection snapshot.
            run_settings: The run's pinned settings; its ``capture.*`` overrides
                narrow the connection's own size/extension ceiling.

        Returns:
            The connector facade.

        Raises:
            ConnectorConfigurationError: The snapshot is unknown or rejected.
            SecretUnavailableError: A referenced secret cannot be read on this worker.
        """
        return await self.connector_pool.connector(
            tenant_id=tenant_id,
            task_id=task_id,
            configuration_fingerprint=configuration_fingerprint,
            run_settings=run_settings,
        )

    async def _close_connection_stores(self) -> None:
        """Dispose the control-plane engine the connection stores use."""
        if self.connection_stores is not None:
            await self.connection_stores.aclose()


def build_ingestion_runtime(
    settings: RuntimeSettings | None = None,
    *,
    normalizer_builder: SourceDocumentNormalizerBuilder | None = None,
    chunking_config: ChunkingConfig | None = None,
    chunking_strategies: tuple[ChunkStrategy, ...] = (),
) -> IngestionRuntime:
    """Build an ingestion runtime through the production object-graph builder.

    Args:
        settings: Runtime settings; read from the environment when omitted.
        normalizer_builder: Builder of source document normalizers; the default when omitted.
        chunking_config: Chunking configuration that replaces the configured one.
        chunking_strategies: Chunk strategies added to the built-in ones.

    Returns:
        The unstarted ingestion runtime.
    """
    from .runtime_builder import build_ingestion_runtime as build

    return build(
        settings,
        normalizer_builder=normalizer_builder,
        chunking_config=chunking_config,
        chunking_strategies=chunking_strategies,
    )
