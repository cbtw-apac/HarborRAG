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
