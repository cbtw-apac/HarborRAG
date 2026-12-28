"""References tolerate incomplete and legacy vector payloads."""

from __future__ import annotations

import pytest

from harborrag_core.domain.document_ref import draft_from_payload

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (" Overview ", ["Overview"]),
        ('["Overview"]', []),
        ("  ['old representation']", []),
        (42, []),
        (None, []),
        ({"key": "value"}, []),
        ([" Heading ", 3, " ", "Details"], ["Heading", "Details"]),
        (("Overview", "Details"), ["Overview", "Details"]),
    ],
)
def test_legacy_section_paths(path: object, expected: list[str]) -> None:
    """Normalize headings without treating strings or mappings as sequences of headings."""
    draft = draft_from_payload(
        {"document_id": "doc", "document_version_id": "v", "section_path": path}
    )
    assert draft.ref.to_dict()["section_path"] == expected


def test_a_missing_kind_alone_needs_no_lookup() -> None:
    """Skip the SQL lookup for information the document table cannot supply."""
    draft = draft_from_payload(
        {
            "document_id": "doc",
            "document_version_id": "v",
            "connector_type": "jira",
            "connection_id": "jira.example",
            "source_scope_id": "scope",
            "source_item_id": "ABC-123",
        }
    )
    assert draft.ref.document_kind is None
    assert not draft.needs_lookup


_BASE = {"document_id": "doc", "document_version_id": "v"}


def test_url_falls_back_to_the_citation_locator_uri() -> None:
    """Jira, Confluence and GitHub carry their link only in the citation locator."""
    draft = draft_from_payload(
        {**_BASE, "citation_locator": {"uri": "https://jira.example/browse/ABC-1"}}
    )
    assert draft.ref.url == "https://jira.example/browse/ABC-1"


def test_web_url_wins_over_the_citation_locator_uri() -> None:
    """SharePoint's ``web_url`` stays the link when both are present."""
    draft = draft_from_payload(
        {
            **_BASE,
            "web_url": "https://contoso.sharepoint.com/sites/a/page.aspx",
            "citation_locator": {"uri": "https://graph.example/items/1"},
        }
    )
    assert draft.ref.url == "https://contoso.sharepoint.com/sites/a/page.aspx"


@pytest.mark.parametrize(
    "locator",
    [None, "https://not-a-mapping.example", {"uri": "file:///etc/passwd"}, {"uri": 7}],
)
def test_no_safe_link_leaves_url_none(locator: object) -> None:
    """An unsafe or malformed locator never becomes the document link."""
    draft = draft_from_payload({**_BASE, "citation_locator": locator})
    assert draft.ref.url is None
