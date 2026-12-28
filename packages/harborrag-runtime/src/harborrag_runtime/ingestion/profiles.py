"""Processing identity: digests of the configuration an ingestion ran with.

A run's identity must change exactly when its parsing or chunking output can change,
so a run setting enters it the same way the run's parser and chunker apply it.
"""

from __future__ import annotations

from collections.abc import Callable

from harborrag_core.ingestion import ProcessingProfile
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_engine.ingestion.chunking import ChunkingConfig, ChunkStrategy
from harborrag_engine.ingestion.chunking.config import cap_chunking_config, pin_chunking_overlap
from harborrag_runtime.config.chunking import ChunkingSettings, chunking_settings_from
from harborrag_runtime.config.errors import ParserConfigurationError
from harborrag_runtime.config.settings import RuntimeSettings

from .chunking_profile import chunk_strategy_fingerprint
from .document.normalization import CANONICAL_NORMALIZER_VERSION

GRAPH_PROJECTION_VERSION = "graph-v5-unique-visible-edges"
"""Source assertions and metadata observations have independent document supports. Legacy
scope-owned assertions are rejected on reads until rebuilt and retired.
"""
VECTOR_PROJECTION_SCHEMA = "vector-v4"


def build_processing_profile(
    settings: RuntimeSettings,
    *,
    chunking_config: ChunkingConfig | None = None,
    chunking_strategies: tuple[ChunkStrategy, ...] = (),
    chunking_settings: ChunkingSettings | None = None,
    run_settings: RunSettings | None = None,
) -> ProcessingProfile:
    """Build the deterministic processing identity shared by clients and workers.

    Args:
        settings: Runtime settings naming the parser and chunking files.
        chunking_config: Profiles that replace those of ``chunking.yaml``. The
            refiner choice always comes from the file or its defaults.
        chunking_strategies: Extra chunking strategies of this deployment.
        chunking_settings: Chunking settings a process captured at start. When given,
            the file is not read again, so the identity matches the chunker the process
            runs with. Without it, the file is read now.
        run_settings: Per-run overrides. They change the identity only when
            they change the chunking limits and overlap, the same way the
            run's chunker applies them.

    Returns:
        The identity every stage of the run compares against stored work.

    Raises:
        ParserConfigurationError: The parser catalog file is missing, unreadable or invalid.
    """
    chunking = chunking_settings or chunking_settings_from(settings)
    chunk_config = chunking_config or chunking.config
    parser_profile = settings.parser_catalog.parser_profile
    if parser_profile is None:
        raise ParserConfigurationError("The parser catalog has no source identity")
    if run_settings is not None:
        if run_settings.chunk_max_tokens is not None:
            chunk_config = cap_chunking_config(chunk_config, run_settings.chunk_max_tokens)
        if run_settings.chunk_overlap_tokens is not None:
            chunk_config = pin_chunking_overlap(chunk_config, run_settings.chunk_overlap_tokens)
    return ProcessingProfile(
        parser_profile=parser_profile,
        normalizer_version=CANONICAL_NORMALIZER_VERSION,
        chunk_strategy=chunk_strategy_fingerprint(
            chunk_config,
            chunking_strategies,
            refiner=chunking.refiner,
        ),
        dense_encoder_profile=settings.dense_encoder_profile,
        sparse_encoder_profile=settings.sparse_encoder_profile,
        graph_projection_version=GRAPH_PROJECTION_VERSION,
        vector_projection_schema=VECTOR_PROJECTION_SCHEMA,
    )


def expected_processing_for(
    settings: RuntimeSettings,
    *,
    chunking_settings: ChunkingSettings,
    chunking_strategies: tuple[ChunkStrategy, ...] = (),
) -> Callable[[RunSettings | None], ProcessingProfile]:
    """Return the processing identity a worker started with ``chunking_settings`` expects.

    The chunking settings are the ones the process captured at start, so editing the file
    afterwards does not change what this worker accepts.
    """

    def expected(run_settings: RunSettings | None) -> ProcessingProfile:
        return build_processing_profile(
            settings,
            chunking_settings=chunking_settings,
            chunking_strategies=chunking_strategies,
            run_settings=run_settings,
        )

    return expected
