"""Regression: Confluence titles with plus signs or only blanks keep their pages."""

from __future__ import annotations

from typing import Any

import pytest
from confluence_test_helpers import CLOUD_BASE, DC_BASE

from harborrag_adapters.connectors.confluence import ConfluenceDeploymentType
from harborrag_adapters.connectors.confluence.mappers import build_source_record
from harborrag_adapters.connectors.confluence.normalization import (
    ConfluencePageInput,
    ConfluencePageNormalizer,
)
from harborrag_core.security.citation_links import safe_citation_uri

pytestmark = pytest.mark.unit

NBSP = "\u00a0"
NNBSP = "\u202f"
SOURCE_URL = f"{DC_BASE}/display/ENG/page"


def _page_payload(title: str, *, ancestors: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "id": "123",
        "title": title,
        "type": "page",
        "space": {"key": "ENG", "id": 98765},
        "version": {"number": 1},
        "ancestors": ancestors,
        "body": {"storage": {"value": "<p>Synthetic body.</p>"}},
    }


@pytest.mark.parametrize(
    ("base_url", "deployment", "link"),
    [
        (DC_BASE, ConfluenceDeploymentType.DATACENTER, "pages/viewpage.action?pageId=123"),
        (CLOUD_BASE, ConfluenceDeploymentType.CLOUD, "spaces/ENG/pages/123"),
    ],
    ids=["datacenter", "cloud"],
)
@pytest.mark.parametrize(
    "title", ["Q3 design review", "CI/CD guide", "What's new? #12", "C++; 50%"]
)
def test_a_page_link_names_the_page_by_id_whatever_its_title(
    base_url: str, deployment: ConfluenceDeploymentType, link: str, title: str
) -> None:
    """Data Center makes no title link for a title with a slash, so neither does this."""
    record = build_source_record(
        _page_payload(title, ancestors=[]),
        base_url=base_url,
        deployment_type=deployment,
        default_space_key="ENG",
    )

    assert record.metadata["url"] == f"{base_url}/{link}"
    assert safe_citation_uri(f"{base_url}/{link}#attachment-9") == f"{base_url}/{link}"


@pytest.mark.parametrize("title", [NBSP, f"{NBSP}{NNBSP} ", ""])
def test_normalize_payload_blank_page_title_falls_back_to_page_id(title: str) -> None:
    """A page whose title is blank normalizes with its ID as the title."""
    payload = _page_payload(title, ancestors=[{"id": "100", "title": "Parent page"}])

    document = ConfluencePageNormalizer().normalize_payload(payload, source_url=SOURCE_URL)

    assert document.title == "123"
    assert document.provenance.extra["ancestor_ids"] == ("100",)
    assert document.provenance.extra["ancestor_titles"] == ("Parent page",)


@pytest.mark.parametrize("blank_title", [NBSP, f"{NNBSP} "])
def test_normalize_payload_blank_ancestor_title_drops_only_that_ancestor(
    blank_title: str,
) -> None:
    """An ancestor with a blank title is dropped and the page still normalizes."""
    payload = _page_payload(
        "Child page",
        ancestors=[
            {"id": "100", "title": "Root page"},
            {"id": "200", "title": blank_title},
        ],
    )

    document = ConfluencePageNormalizer().normalize_payload(payload, source_url=SOURCE_URL)

    assert document.title == "Child page"
    assert document.provenance.extra["ancestor_ids"] == ("100",)
    assert document.provenance.extra["ancestor_titles"] == ("Root page",)


@pytest.mark.parametrize(
    "title",
    ["Q3 design review", "Resume ", f"Q3{NBSP}design{NNBSP}review", "C++ guide"],
)
def test_from_api_payload_non_blank_titles_are_kept_unchanged(title: str) -> None:
    """Titles that are not blank keep their exact whitespace."""
    payload = _page_payload(title, ancestors=[{"id": "100", "title": f"Parent{NBSP}page "}])

    page = ConfluencePageInput.from_api_payload(payload, source_url=SOURCE_URL)

    assert page.title == title
    assert page.ancestors == (("100", f"Parent{NBSP}page "),)
