"""A search hit's or evidence read's locator carries only a safe source page, whatever it held."""

from __future__ import annotations

import pytest

from harborrag_app.operations.schemas.evidence import EvidenceOut
from harborrag_app.operations.schemas.search import SearchHit
from harborrag_core.contracts.reader import EvidenceReadItem
from harborrag_core.domain.retrieval import RetrievalResult

pytestmark = [pytest.mark.unit, pytest.mark.acl]

SIGNED_URI = "https://rustfs.example.test/artifacts/k?X-Amz-Signature=abc&X-Amz-Credential=c"


def test_search_hit_locator_drops_a_signed_link_and_keeps_its_range() -> None:
    """A passage whose locator holds a presigned URL gives a hit without any link.

    Mutant killed: the search hit mapping the raw locator, such as
    ``locator=metadata.get("citation_locator", {})``.
    """
    result = RetrievalResult(
        id="chunk-1",
        text="Alpha depends on Beta.",
        score=0.9,
        metadata={
            "document_id": "document-1",
            "document_version_id": "version-1",
            "citation_locator": {"uri": SIGNED_URI, "page_start": 2, "page_end": 2},
        },
    )

    hit = SearchHit.from_result(result)

    assert hit.citation.locator == {"page_start": 2, "page_end": 2}


def test_search_hit_of_an_untitled_document_has_no_title_as_its_evidence_read_does() -> None:
    """A document without a title gives a null title, never an empty one, on both routes.

    Search metadata holds ``""`` for a missing title, and an evidence item ``None``.

    Mutant killed: the search hit passing the empty title on.
    """
    result = RetrievalResult(
        id="chunk-1",
        text="Alpha depends on Beta.",
        score=0.9,
        metadata={
            "document_id": "document-1",
            "document_version_id": "version-1",
            "document_title": "",
            "section_path": ["Setup", "Rollback"],
            "citation_locator": {"source_element_ids": [], "page_start": 2, "page_end": 2},
        },
    )
    item = EvidenceReadItem(
        chunk_id="chunk-1",
        availability="available",
        text="Alpha depends on Beta.",
        document_id="document-1",
        document_version_id="version-1",
        document_title=None,
        section_path=("Setup", "Rollback"),
        citation_locator={"source_element_ids": [], "page_start": 2, "page_end": 2},
    )

    hit = SearchHit.from_result(result)

    assert hit.citation.title is None
    assert (
        hit.model_dump(exclude={"score", "relevance"}) == EvidenceOut.from_item(item).model_dump()
    )


def test_evidence_locator_drops_a_signed_link_and_keeps_its_range() -> None:
    """An evidence item whose locator holds a presigned URL reads back without any link.

    The engine's reader already sanitizes the locator, so this test alone covers the
    response schema's own layer.

    Mutant killed: the evidence response mapping the raw locator, such as
    ``locator=item.citation_locator``.
    """
    item = EvidenceReadItem(
        chunk_id="chunk-1",
        availability="available",
        text="Alpha depends on Beta.",
        document_id="document-1",
        document_version_id="version-1",
        citation_locator={"uri": SIGNED_URI, "page_start": 2, "page_end": 2, "bucket": "b"},
    )

    evidence = EvidenceOut.from_item(item)

    assert evidence.citation.locator == {"page_start": 2, "page_end": 2}
