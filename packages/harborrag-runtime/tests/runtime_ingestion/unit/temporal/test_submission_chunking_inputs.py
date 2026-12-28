"""A submission computes the chunking identity of the worker that runs it."""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_core.ingestion.run_contracts import SourceSubmission
from harborrag_engine.ingestion.chunking import ChunkingConfig
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.ingestion.profiles import build_processing_profile
from harborrag_runtime.ingestion.source.service import check_processing_profile
from harborrag_runtime.temporal.submission import build_source_input
from runtime_ingestion.connection_support import resolved_connection

pytestmark = pytest.mark.unit

_CUSTOM = ChunkingConfig(create_route_chunks=False)


def _settings(tmp_path: Path) -> RuntimeSettings:
    parsers = tmp_path / "parsers.yaml"
    parsers.write_text(
        "version: 1\nparsers: {pdf: {parser: pdf, settings: {profile: fast}}}\n", encoding="utf-8"
    )
    return RuntimeSettings(parser_config_path=parsers)


def _submission() -> SourceSubmission:
    return SourceSubmission(task_id="task-1", tenant_id="tenant-1", connector_name="docs")


def _connection():  # type: ignore[no-untyped-def]
    return resolved_connection(
        "jira",
        credentials={
            "base_url": "https://jira.example.test",
            "email": "bot@example.test",
            "api_token": {"secret_ref": "secret://db/first"},
        },
        config={"project_keys": ["DOCS"]},
    )


def test_submission_with_worker_chunking_inputs_matches_the_worker_build(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    worker_expected = build_processing_profile(settings, chunking_config=_CUSTOM)

    submitted = build_source_input(
        settings, _submission(), connection=_connection(), chunking_config=_CUSTOM
    ).processing

    check_processing_profile(submitted, worker_expected)


def test_submission_without_worker_chunking_inputs_is_rejected_by_a_custom_worker(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    worker_expected = build_processing_profile(settings, chunking_config=_CUSTOM)

    submitted = build_source_input(settings, _submission(), connection=_connection()).processing

    assert submitted.chunk_strategy != worker_expected.chunk_strategy
    with pytest.raises(ValueError, match="chunk_strategy"):
        check_processing_profile(submitted, worker_expected)
