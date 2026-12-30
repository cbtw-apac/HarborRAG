"""Builder for the production ingestion object graph."""

from __future__ import annotations

import logging
from dataclasses import replace

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_adapters.connectors.rate_limiting import ConnectorRateLimiter
from harborrag_adapters.models.embed import HarborEmbedClient, HarborEmbedClientConfig
from harborrag_adapters.models.runtime import ResourceOwnership
from harborrag_adapters.repositories.object_store import (
    CanonicalCommentArtifactRepository,
    CanonicalDocumentArtifactRepository,
    CanonicalTableArtifactRepository,
    ChunkArtifactReader,
    ChunkArtifactWriter,
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
    ProjectionArtifactRepository,
    RawDocumentArtifactRepository,
)
from harborrag_core.chunking.tokenization import ApproximateTokenCounter
from harborrag_core.ingestion import SparseEncoderProfile
from harborrag_engine.ingestion import (
    BaseChunker,
    BaseDocumentNormalizer,
    BM25SparseEncoder,
    ChunkingConfig,
    ChunkRepresentationEncoder,
    ChunkStrategy,
    RepresentationEncodingPolicy,
    RepresentationReuseService,
    VectorProjectionPolicy,
    VectorProjectionStore,
    build_chunking_service,
)
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupService
from harborrag_engine.ingestion.maintenance.reindex import DocumentReindexService
from harborrag_engine.ingestion.normalizers.builder import SourceDocumentNormalizerBuilder
from harborrag_engine.ingestion.release.dependencies import DocumentReleaseDependencies
from harborrag_engine.ingestion.release.pipeline import DocumentStagePipeline
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_runtime.composition.config_store import build_config_provider
from harborrag_runtime.composition.connection_stores import build_connection_stores
from harborrag_runtime.composition.resources import (
    build_ingestion_control,
    build_knowledge_graph,
    build_object_store,
    build_vector_repository,
    check_embedding_dimensions,
    embedding_dimensions,
    resource_hints,
    resource_targets,
)
from harborrag_runtime.config.chunking import RefinerConfig, chunking_settings_from
from harborrag_runtime.config.graph_build import GraphBuildConfig
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config_store.run_settings import RunSettingsResolver
from harborrag_runtime.connections import default_secret_resolver
from harborrag_runtime.observability.parse_timing import TimedDocumentParser
from harborrag_runtime.rate_limiting import build_connector_rate_limiter

from .chunking_profile import build_refiner, default_chunking_config
from .composition import IngestionRuntime
from .connections import (
    ConnectionHealth,
    ConnectionResolver,
    ConnectorPool,
    SourceLabelResolver,
)
from .document.normalizers import default_source_document_normalizer_builder
from .document.run_tools import RunTools
from .failure_classification import ingestion_failure_classifier
from .field_indexes import declared_field_indexes
from .maintenance.relation_repair import GraphRelationRepairService
from .maintenance.retention import RetiredVersionPurgeService
from .observability import IngestionTelemetry, build_model_telemetry
from .profiles import build_processing_profile, expected_processing_for
from .source.plan import SourcePlanRepository
from .source.service import SourceIngestionService

logger = logging.getLogger("harborrag.runtime.ingestion.runtime_builder")


class IngestionRuntimeBuilder:
    """Assemble one runtime graph without performing external I/O.

    Args:
        settings: Runtime settings the graph is built from.
        normalizer_builder: Source normalizer builder; the built-in providers when omitted.
        chunking_config: Chunking configuration overriding the settings'.
        chunking_strategies: Extra chunk strategies registered next to the built-in ones.
    """

    def __init__(
        self,
        settings: RuntimeSettings,
        *,
        normalizer_builder: SourceDocumentNormalizerBuilder | None = None,
        chunking_config: ChunkingConfig | None = None,
        chunking_strategies: tuple[ChunkStrategy, ...] = (),
    ) -> None:
        """Retain the deployment configuration and optional processing implementations."""
        self._settings = settings
        self._normalizer_builder = (
            normalizer_builder or default_source_document_normalizer_builder()
        )
        self._chunking_config = chunking_config
        self._chunking_strategies = tuple(chunking_strategies)

    def build(self) -> IngestionRuntime:
        """Create the clients and services of the ingestion runtime without connecting them."""
        settings = self._settings
        telemetry = IngestionTelemetry(
            metrics_port=settings.metrics_port,
            metrics_bind_address=settings.metrics_bind_address,
        )
        parser = settings.parser_catalog.build_harbor_parser()
        chunking = chunking_settings_from(settings)
        boot_chunking = replace(chunking, config=self._chunking_config or chunking.config)
        boot_chunker = build_default_chunker(
            config=boot_chunking.config,
            additional_strategies=self._chunking_strategies,
            refiner=chunking.refiner,
        )
        rate_limiter = self._rate_limiter(telemetry)
        stores = build_connection_stores(settings)
        embed_client, model, dimensions = self._embedding_client()
        control = build_ingestion_control(settings)
        object_store = build_object_store(settings)
        vectors = build_vector_repository(settings)
        graph = build_knowledge_graph(settings)
        artifacts = ImmutableArtifactWriter(object_store)
        artifact_reader = ImmutableArtifactReader(object_store)
        vector_store = VectorProjectionStore(
            vectors,
            VectorProjectionPolicy(
                dimension=dimensions,
                field_indexes=declared_field_indexes(GraphBuildConfig.from_settings(settings)),
            ),
        )
        canonical_artifacts = CanonicalDocumentArtifactRepository(
            artifacts,
            artifact_reader,
        )
        chunk_reader = ChunkArtifactReader(artifact_reader)
        boot_representations = RepresentationReuseService(
            ChunkRepresentationEncoder(
                embed_client,
                BM25SparseEncoder(self._sparse_profile()),
                RepresentationEncodingPolicy(
                    logical_model=model,
                    dense_profile_id=settings.dense_encoder_profile,
                    dense_dimension=dimensions,
                ),
            )
        )
        run_tools = RunTools(
            parser=parser,
            chunker=boot_chunker,
            chunking=boot_chunking,
            build_chunker=lambda config: build_default_chunker(
                config=config,
                additional_strategies=self._chunking_strategies,
                refiner=chunking.refiner,
            ),
            representations=boot_representations,
            build_representations=lambda batch_size: RepresentationReuseService(
                ChunkRepresentationEncoder(
                    embed_client,
                    BM25SparseEncoder(self._sparse_profile()),
                    RepresentationEncodingPolicy(
                        logical_model=model,
                        dense_profile_id=settings.dense_encoder_profile,
                        dense_dimension=dimensions,
                        batch_size=batch_size,
                    ),
                )
            ),
        )
        dependencies = DocumentReleaseDependencies(
            parser=TimedDocumentParser(parser, telemetry),
            normalizer=self.build_document_normalizer(),
            chunker=boot_chunker,
            representations=boot_representations,
            control=control,
            raw_artifacts=RawDocumentArtifactRepository(artifacts, artifact_reader),
            canonical_artifacts=canonical_artifacts,
            comment_artifacts=CanonicalCommentArtifactRepository(
                artifacts,
                artifact_reader,
            ),
            table_artifacts=CanonicalTableArtifactRepository(
                artifacts,
                artifact_reader,
            ),
            chunk_writer=ChunkArtifactWriter(artifacts, artifact_reader),
            chunk_reader=chunk_reader,
            projection_artifacts=ProjectionArtifactRepository(
                artifacts,
                artifact_reader,
            ),
            vector_store=vector_store,
            graph_store=graph,
            failures=ingestion_failure_classifier(),
            parser_for=lambda run: TimedDocumentParser(run_tools.parser_for(run), telemetry),
            chunker_for=run_tools.chunker_for,
            representations_for=run_tools.representations_for,
        )

        stages = DocumentStagePipeline(dependencies)
        documents = DocumentReleaseService(dependencies, pipeline=stages)
        relations = GraphRelationRepairService(
            control=control,
            canonical_artifacts=canonical_artifacts,
            chunk_reader=chunk_reader,
            graph_store=graph,
            max_concurrency=settings.graph_relation_repair_concurrency,
        )
        config = build_config_provider(settings, engine=stores.engine, store=stores.config_store)
        source_labels = SourceLabelResolver(stores.connections, stores.projects)
        return IngestionRuntime(
            connector_pool=ConnectorPool(
                revisions=stores.revisions,
                secrets=default_secret_resolver(stores.secrets),
                parser=parser,
                destination_policy=replace(
                    DestinationPolicy.from_environ(),
                    on_response=telemetry.record_connector_response,
                ),
                rate_limiter=rate_limiter,
            ),
            connection_health=ConnectionHealth(stores.connections),
            connection_resolver=ConnectionResolver(
                stores.connections,
                stores.revisions,
                labels=source_labels,
                run_settings=RunSettingsResolver(config),
            ),
            source_labels=source_labels,
            connection_stores=stores,
            config=config,
            chunking_config=self._chunking_config,
            chunking_strategies=self._chunking_strategies,
            processing=build_processing_profile(
                settings,
                chunking_config=self._chunking_config,
                chunking_strategies=self._chunking_strategies,
            ),
            control=control,
            documents=documents,
            stages=stages,
            sources=SourceIngestionService(
                control=control,
                documents=documents,
                relations=relations,
                expected_processing=expected_processing_for(
                    settings,
                    chunking_settings=boot_chunking,
                    chunking_strategies=self._chunking_strategies,
                ),
            ),
            relations=relations,
            cleanup=ProjectionCleanupService(
                control=control,
                vector_store=vector_store,
                graph_store=graph,
            ),
            retention=RetiredVersionPurgeService(
                control=control,
                object_store=object_store,
                retention_days=settings.retired_version_retention_days,
            ),
            reindex=DocumentReindexService(dependencies, pipeline=stages),
            source_plans=SourcePlanRepository(artifacts, artifact_reader),
            object_store=object_store,
            vector_repository=vectors,
            graph_repository=graph,
            embed_client=embed_client,
            connector_rate_limiter=rate_limiter,
            telemetry=telemetry,
            resource_targets=resource_targets(settings),
            resource_hints=resource_hints(settings),
        )

    def build_document_normalizer(self) -> BaseDocumentNormalizer:
        """Build the configured immutable provider router."""
        return self._normalizer_builder.build()

    def _rate_limiter(self, telemetry: IngestionTelemetry) -> ConnectorRateLimiter:
        return build_connector_rate_limiter(
            self._settings,
            on_wait=lambda scope, wait_seconds: telemetry.record_rate_limit_wait(
                scope.connector_type,
                wait_seconds,
            ),
        )

    def _embedding_client(self) -> tuple[HarborEmbedClient, str, int]:
        settings = self._settings
        config = HarborEmbedClientConfig.from_file(settings.model_config_path)
        model = settings.embedding_model or config.default_model
        if settings.embedding_dimensions:
            dimensions = settings.embedding_dimensions
            check_embedding_dimensions(config, model, dimensions)
        else:
            dimensions = embedding_dimensions(config, model)
        client = HarborEmbedClient.from_config(
            config,
            telemetry=build_model_telemetry(
                config,
                langfuse_enabled=settings.langfuse_enabled,
            ),
            telemetry_ownership=ResourceOwnership.OWNED,
        )
        return client, model, dimensions

    def _sparse_profile(self) -> SparseEncoderProfile:
        settings = self._settings
        return SparseEncoderProfile(
            profile_id=settings.sparse_encoder_profile,
            k=settings.sparse_k,
            b=settings.sparse_b,
            fixed_avg_len=settings.sparse_fixed_avg_len,
        )


def build_default_chunker(
    *,
    config: ChunkingConfig | None = None,
    additional_strategies: tuple[ChunkStrategy, ...] = (),
    refiner: RefinerConfig | None = None,
) -> BaseChunker:
    """Build canonical chunking with optional source-owned extensions."""
    token_counter = ApproximateTokenCounter()
    return build_chunking_service(
        config=config or default_chunking_config(),
        token_counter=token_counter,
        refiner=build_refiner(token_counter, refiner),
        additional_strategies=additional_strategies,
    )


def build_ingestion_runtime(
    settings: RuntimeSettings | None = None,
    *,
    normalizer_builder: SourceDocumentNormalizerBuilder | None = None,
    chunking_config: ChunkingConfig | None = None,
    chunking_strategies: tuple[ChunkStrategy, ...] = (),
) -> IngestionRuntime:
    """Build the production ingestion object graph without starting resources."""
    return IngestionRuntimeBuilder(
        settings or RuntimeSettings(),
        normalizer_builder=normalizer_builder,
        chunking_config=chunking_config,
        chunking_strategies=chunking_strategies,
    ).build()
