"""Compatibility construction of Temporal-specific source workflow inputs."""

from __future__ import annotations

from harborrag_core.ingestion.run_contracts import SourceSubmission
from harborrag_engine.ingestion.chunking import ChunkingConfig, ChunkStrategy
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.execution.gateway import prepare_configured_source_submission
from harborrag_runtime.ingestion.connections import ResolvedConnection

from .gateway import to_temporal_source
from .schemas import SourceIngestionInput


def build_source_input(
    settings: RuntimeSettings,
    submission: SourceSubmission,
    *,
    connection: ResolvedConnection,
    chunking_config: ChunkingConfig | None = None,
    chunking_strategies: tuple[ChunkStrategy, ...] = (),
) -> SourceIngestionInput:
    """Build the Temporal workflow input for a submission and its resolved connection."""
    return to_temporal_source(
        prepare_configured_source_submission(
            settings,
            submission,
            connection=connection,
            chunking_config=chunking_config,
            chunking_strategies=chunking_strategies,
        )
    )
