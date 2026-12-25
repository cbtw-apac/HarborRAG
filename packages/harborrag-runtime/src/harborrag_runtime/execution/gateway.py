"""Default gateway composition; applications may inject another implementation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from harborrag_core.ingestion.run_contracts import PreparedSourceSubmission, SourceSubmission
from harborrag_engine.ingestion.chunking import ChunkingConfig, ChunkStrategy
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config.temporal import TemporalRuntimeConfig
from harborrag_runtime.ingestion_contracts import IngestionGateway
from harborrag_runtime.scheduling import ScheduleBackend
from harborrag_runtime.temporal.optional import load_temporal_attribute

from .source_submission import SourceSubmissionDefaults, prepare_source_submission

if TYPE_CHECKING:
    from temporalio.client import Client

    from harborrag_runtime.ingestion.connections import ResolvedConnection
    from harborrag_runtime.temporal.client import IngestionTemporalClient
    from harborrag_runtime.temporal.schedules import TemporalScheduleBackend


@dataclass(frozen=True, slots=True)
class IngestionGatewayDescription:
    """Provider and health settings of the ingestion gateway."""

    provider: str
    health_timeout_seconds: float
    details: Mapping[str, object]


def describe_ingestion_gateway(settings: RuntimeSettings) -> IngestionGatewayDescription:
    """Describe the ingestion gateway the settings select."""
    config = TemporalRuntimeConfig.from_settings(settings)
    return IngestionGatewayDescription(
        provider="temporal",
        health_timeout_seconds=config.health_timeout_seconds,
        details={"target": config.connection.target, "namespace": config.connection.namespace},
    )


def prepare_configured_source_submission(
    settings: RuntimeSettings,
    submission: SourceSubmission,
    *,
    connection: ResolvedConnection,
    chunking_config: ChunkingConfig | None = None,
    chunking_strategies: tuple[ChunkStrategy, ...] = (),
) -> PreparedSourceSubmission:
    """Translate the shared ingestion batch policy at composition only.

    Reads only the ingestion section: this runs on the direct path too, which
    never connects to Temporal and must not be failed by its deployment config.

    ``chunking_config`` and ``chunking_strategies`` must be the ones the worker that
    runs the source was built with. Otherwise the submitted processing identity differs
    from the worker's, and the worker rejects the run.
    """
    defaults = TemporalRuntimeConfig.ingestion_from_settings(settings)
    return prepare_source_submission(
        settings,
        submission,
        connection=connection,
        defaults=SourceSubmissionDefaults(
            batch_size=defaults.batch_size,
            document_concurrency=defaults.document_concurrency,
        ),
        chunking_config=chunking_config,
        chunking_strategies=chunking_strategies,
    )


async def connect_temporal_client(config: TemporalRuntimeConfig) -> IngestionTemporalClient:
    """Legacy factory retained while optional SDK imports remain at the boundary."""
    client_type = cast(
        "type[IngestionTemporalClient]",
        load_temporal_attribute("harborrag_runtime.temporal.client", "IngestionTemporalClient"),
    )
    return await client_type.connect(config)


async def connect_ingestion_gateway(settings: RuntimeSettings) -> IngestionGateway:
    """Connect the ingestion gateway the settings select."""
    from harborrag_runtime.temporal.gateway import TemporalIngestionGateway

    return TemporalIngestionGateway(
        await connect_temporal_client(TemporalRuntimeConfig.from_settings(settings))
    )


async def connect_schedule_backend(settings: RuntimeSettings) -> ScheduleBackend:
    """Connect the schedule backend the settings select."""
    config = TemporalRuntimeConfig.from_settings(settings)
    connect = cast(
        "Callable[[TemporalRuntimeConfig], Awaitable[Client]]",
        load_temporal_attribute("harborrag_runtime.temporal.connection", "connect_temporal_client"),
    )
    backend_type = cast(
        "type[TemporalScheduleBackend]",
        load_temporal_attribute("harborrag_runtime.temporal.schedules", "TemporalScheduleBackend"),
    )
    return backend_type(await connect(config), config)
