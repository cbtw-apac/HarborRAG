"""Processing identity: digests of the configuration an ingestion ran with.

A run's identity must change exactly when its parsing or chunking output can change,
so a run setting enters it the same way the run's parser and chunker apply it.
"""

from __future__ import annotations

from functools import cache
from hashlib import sha256
from pathlib import Path

from harborrag_core.ingestion import ProcessingProfile
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_engine.ingestion.chunking import ChunkingConfig, ChunkStrategy
from harborrag_engine.ingestion.chunking.config import cap_chunking_config, pin_chunking_overlap
from harborrag_runtime.config.chunking import chunking_settings_from
from harborrag_runtime.config.errors import ParserConfigurationError
from harborrag_runtime.config.settings import RuntimeSettings

from .chunking_profile import chunk_strategy_fingerprint
from .document.normalization import CANONICAL_NORMALIZER_VERSION

GRAPH_PROJECTION_VERSION = "graph-v5-unique-visible-edges"
"""Source assertions and metadata observations have independent document supports. Legacy
scope-owned assertions are rejected on reads until rebuilt and retired.
"""
VECTOR_PROJECTION_SCHEMA = "vector-v2"


def build_processing_profile(
    settings: RuntimeSettings,
    *,
    chunking_config: ChunkingConfig | None = None,
    chunking_strategies: tuple[ChunkStrategy, ...] = (),
    run_settings: RunSettings | None = None,
) -> ProcessingProfile:
    """Build the deterministic processing identity shared by clients and workers.

    Args:
        settings: Runtime settings naming the parser and chunking files.
        chunking_config: Profiles that replace those of ``chunking.yaml``. The
            refiner choice always comes from the file or its defaults.
        chunking_strategies: Extra chunking strategies of this deployment.
        run_settings: Per-run overrides. They change the identity only when
            they change the chunking limits and overlap, the same way the
            run's chunker applies them.

    Returns:
        The identity every stage of the run compares against stored work.

    Raises:
        ParserConfigurationError: The parser catalog file is missing or unreadable.
    """
    chunking = chunking_settings_from(settings)
    chunk_config = chunking_config or chunking.config
    parser_profile = _parser_catalog_digest(settings.parser_config_path)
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


def configuration_file_digest(prefix: str, path: Path) -> str:
    """Return ``prefix`` plus a short digest of the file's bytes."""
    digest = sha256(path.read_bytes()).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _parser_catalog_digest(path: Path) -> str:
    """Digest the parser catalog, reporting a missing file as a configuration error.

    Cached for the life of the process, from the first successful read: the boot
    parser this digest stands for is itself built once and never rebuilt, so a
    file edit on disk after that first read must not drift the identity away
    from what the running parser actually does. A missing or unreadable file is
    not cached, so the next call retries once the file exists.
    """
    try:
        return _cached_configuration_file_digest(path.resolve())
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise ParserConfigurationError(
            f"Parser configuration file cannot be read: {path} ({reason})"
        ) from error


@cache
def _cached_configuration_file_digest(resolved_path: Path) -> str:
    return configuration_file_digest("parser", resolved_path)
