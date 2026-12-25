"""A submitted processing identity must match the worker's own build."""

from __future__ import annotations

import pytest

from harborrag_core.ingestion import ProcessingProfile
from harborrag_runtime.ingestion.source.service import (
    ProcessingProfileMismatchError,
    check_processing_profile,
)


def _profile(**overrides: str) -> ProcessingProfile:
    values = {
        "parser_profile": "parser-a",
        "normalizer_version": "norm-1",
        "chunk_strategy": "chunk-a",
        "dense_encoder_profile": "dense-a",
        "sparse_encoder_profile": "sparse-a",
        "graph_projection_version": "graph-v5",
        "vector_projection_schema": "vector-v4",
    }
    values.update(overrides)
    return ProcessingProfile(**values)


def test_matching_profile_passes() -> None:
    check_processing_profile(_profile(), _profile())


def test_foreign_vector_schema_fails_and_names_the_field() -> None:
    submitted = _profile(vector_projection_schema="vector-v3")

    with pytest.raises(ProcessingProfileMismatchError) as caught:
        check_processing_profile(submitted, _profile())

    assert "vector_projection_schema" in str(caught.value)


def test_any_single_field_difference_fails() -> None:
    submitted = _profile(chunk_strategy="chunk-other")

    with pytest.raises(ProcessingProfileMismatchError) as caught:
        check_processing_profile(submitted, _profile())

    assert "chunk_strategy" in str(caught.value)
    assert "vector_projection_schema" not in str(caught.value)
