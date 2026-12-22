"""Retrieval surfaces the document title and section it already stores.

Two Confluence pages -- "FE Onboarding Checklist" and "BE Onboarding
checklist" -- retrieved together were merged into one incoherent list,
because the prompt identified each source only by an opaque
``document_id`` hash. The titles were in the vector payload the whole time
and were dropped when the result was projected.
"""

from __future__ import annotations

import pytest

from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import (
    FakeChunkReader,
    FakeEmbedClient,
    FakeVectorRepository,
    reader_access,
)
from harborrag_engine.testing.retrieval_fakes import policy as _policy
from harborrag_engine.testing.retrieval_fakes import resources as _resources

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_results_carry_the_document_title_and_section() -> None:
    """Each result carries its document title and section path from the payload."""
    service = RuntimeRetrievalService(
        resources=_resources(
            embed=FakeEmbedClient(),
            vectors=FakeVectorRepository(),
            chunks=FakeChunkReader(),
        ),
        policy=_policy(),
    )

    report = await service.retrieve(
        "release acceptance",
        tenant_id="tenant-1",
        top_k=2,
        options=RetrievalOptions(),
        access=reader_access(),
    )

    metadata = report.results[0].metadata
    assert metadata["document_title"] == "FE Onboarding Checklist"
    assert metadata["section_path"] == ["Onboarding", "Accounts"]


@pytest.mark.asyncio
async def test_missing_title_and_section_degrade_to_empty_not_missing() -> None:
    """A payload without them still projects: older chunks predate the fields."""
    vectors = FakeVectorRepository()
    vectors.drop_provenance = True  # type: ignore[attr-defined]
    service = RuntimeRetrievalService(
        resources=_resources(embed=FakeEmbedClient(), vectors=vectors, chunks=FakeChunkReader()),
        policy=_policy(),
    )

    report = await service.retrieve(
        "release acceptance",
        tenant_id="tenant-1",
        top_k=2,
        options=RetrievalOptions(),
        access=reader_access(),
    )

    assert report.results[0].metadata["document_title"] == ""
    assert report.results[0].metadata["section_path"] == []
