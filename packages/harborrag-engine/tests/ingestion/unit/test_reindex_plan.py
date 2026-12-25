"""Connector-free reindex planning policy."""

from __future__ import annotations

import pytest

from harborrag_core.ingestion import ProcessingProfile
from harborrag_engine.ingestion.maintenance.reindex_plan import (
    NextScanRequiredError,
    ReindexPlan,
    processing_profile_from_canonical,
)

from .chunking_helpers import make_document


def _profile(**updates: str) -> ProcessingProfile:
    return ProcessingProfile(
        parser_profile="parser-v1",
        normalizer_version="canonical-v1",
        chunk_strategy="chunks-v1",
        dense_encoder_profile="dense-v1",
        sparse_encoder_profile="sparse-v1",
        graph_projection_version="graph-v1",
        vector_projection_schema="payload-v1",
    ).model_copy(update=updates)


@pytest.mark.parametrize(
    ("updates", "expected"),
    (
        (
            {"dense_encoder_profile": "dense-v2"},
            (False, True, False, False, True),
        ),
        (
            {"sparse_encoder_profile": "sparse-v2"},
            (False, False, True, False, True),
        ),
        (
            {"chunk_strategy": "chunks-v2"},
            (True, True, True, True, True),
        ),
        (
            {"graph_projection_version": "graph-v2"},
            (False, False, False, True, False),
        ),
        (
            {"vector_projection_schema": "payload-v2"},
            (False, False, False, False, True),
        ),
    ),
)
def test_reindex_plan_selects_only_stale_lanes(
    updates: dict[str, str],
    expected: tuple[bool, bool, bool, bool, bool],
) -> None:
    """Rebuild only the lanes affected by a processing profile change."""
    plan = ReindexPlan.between(_profile(), _profile(**updates))

    assert (
        plan.rebuild_chunks,
        plan.regenerate_dense,
        plan.regenerate_sparse,
        plan.rebuild_graph,
        plan.rebuild_vector_projection,
    ) == expected


def test_connector_free_plan_rejects_parser_and_normalizer_changes() -> None:
    """Require replay when canonical inputs change."""
    with pytest.raises(ValueError, match="raw-artifact replay"):
        ReindexPlan.between(_profile(), _profile(parser_profile="parser-v2"))
    with pytest.raises(ValueError, match="raw-artifact replay"):
        ReindexPlan.between(_profile(), _profile(normalizer_version="canonical-v2"))


def test_reindex_requires_fresh_fetch_for_legacy_confluence_pages() -> None:
    """Reject a stored page that predates ownership and publisher capture."""
    legacy = make_document(
        [],
        source="confluence",
        content_type="confluence_page",
        extra={"page_id": "42", "processing_profile": _profile().model_dump(mode="json")},
    )
    with pytest.raises(NextScanRequiredError, match="fresh Confluence fetch"):
        processing_profile_from_canonical(legacy)


@pytest.mark.parametrize("profile", [None, {"parser_profile": "parser-v1"}])
def test_an_unusable_profile_is_not_left_to_the_next_scan(profile: object) -> None:
    """Keep a broken stored profile apart from a page that only needs its next scan."""
    document = make_document(
        [],
        content_type="confluence_page",
        extra={"page_contributors": [], "processing_profile": profile},
    )
    with pytest.raises(ValueError) as raised:
        processing_profile_from_canonical(document)
    assert not isinstance(raised.value, NextScanRequiredError)


@pytest.mark.parametrize(
    ("content_type", "metadata"),
    [
        ("confluence_page", {"page_owner": None, "page_contributors": []}),
        ("confluence_page", {"page_owner": "Ada", "page_contributors": ["Grace"]}),
        ("application/pdf", {}),
        ("jira_issue", {}),
    ],
)
def test_reindex_accepts_current_pages_and_unrelated_documents(
    content_type: str, metadata: dict[str, object]
) -> None:
    """Allow an explicitly empty publisher list and preserve other document types."""
    document = make_document(
        [],
        content_type=content_type,
        extra={**metadata, "processing_profile": _profile().model_dump(mode="json")},
    )
    current = processing_profile_from_canonical(document)
    assert ReindexPlan.between(current, _profile(chunk_strategy="chunks-v2")).rebuild_chunks
