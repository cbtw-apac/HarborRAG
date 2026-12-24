"""The processing identity uses the chunking settings a process captured at start."""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_runtime.config.chunking import chunking_settings_from
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.ingestion.profiles import build_processing_profile, expected_processing_for
from harborrag_runtime.ingestion.source.service import (
    ProcessingProfileMismatchError,
    check_processing_profile,
)

pytestmark = pytest.mark.unit

# A profiles section replaces the built-in ones, so every profile the source mapping names is kept.
_CANONICAL_900 = """version: 1
profiles:
  canonical:
    strategy: canonical
    limits: {minimum_tokens: 120, target_tokens: 700, maximum_tokens: 900, overlap_tokens: 0}
  jira:
    strategy: jira
    limits: {minimum_tokens: 80, target_tokens: 600, maximum_tokens: 1000, overlap_tokens: 40}
  confluence:
    strategy: confluence
    limits: {minimum_tokens: 120, target_tokens: 750, maximum_tokens: 1200, overlap_tokens: 0}
"""


def _settings(tmp_path: Path) -> tuple[RuntimeSettings, Path]:
    parser = tmp_path / "parsers.yaml"
    parser.write_text(
        "version: 1\nparsers: {pdf: {parser: pdf, settings: {profile: fast}}}\n", encoding="utf-8"
    )
    chunking = tmp_path / "chunking.yaml"
    chunking.write_text("version: 1\n", encoding="utf-8")
    return RuntimeSettings(parser_config_path=parser, chunking_config_path=chunking), chunking


def test_captured_chunking_settings_ignore_later_edits_to_the_file(tmp_path: Path) -> None:
    settings, chunking = _settings(tmp_path)
    boot = chunking_settings_from(settings)
    booted = build_processing_profile(settings, chunking_settings=boot)

    chunking.write_text("version: 1\ncreate_route_chunks: false\n", encoding="utf-8")

    assert build_processing_profile(settings, chunking_settings=boot) == booted
    assert build_processing_profile(settings).chunk_strategy != booted.chunk_strategy


def test_gate_refuses_a_run_submitted_after_maximum_tokens_changed(tmp_path: Path) -> None:
    """The worker keeps the maximum it loaded, and the gate refuses the edited identity."""
    settings, chunking = _settings(tmp_path)
    expected = expected_processing_for(settings, chunking_settings=chunking_settings_from(settings))

    chunking.write_text(_CANONICAL_900, encoding="utf-8")
    # The API builds the submitted identity from the edited file, as it does on submit.
    submitted = build_processing_profile(settings)

    with pytest.raises(ProcessingProfileMismatchError, match="chunk_strategy"):
        check_processing_profile(submitted, expected(None))


def test_gate_accepts_the_unchanged_worker_identity(tmp_path: Path) -> None:
    settings, chunking = _settings(tmp_path)
    expected = expected_processing_for(settings, chunking_settings=chunking_settings_from(settings))

    chunking.write_text(_CANONICAL_900, encoding="utf-8")

    # A worker that restarts after the edit captures the new file and accepts the new identity.
    restarted = expected_processing_for(
        settings, chunking_settings=chunking_settings_from(settings)
    )
    check_processing_profile(build_processing_profile(settings), restarted(None))
    with pytest.raises(ProcessingProfileMismatchError):
        check_processing_profile(build_processing_profile(settings), expected(None))
