"""Owner and contributors are read from the page payload and kept on the document."""

from __future__ import annotations

from typing import Any

import pytest
from confluence_test_helpers import CLOUD_BASE

from harborrag_adapters.connectors.confluence.normalization import (
    ConfluencePageInput,
    ConfluencePageNormalizer,
)

pytestmark = pytest.mark.unit

SOURCE_URL = f"{CLOUD_BASE}/wiki/spaces/ENG/pages/1"


def _payload(history: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "1",
        "title": "Runbook",
        "space": {"id": 9, "key": "ENG"},
        "version": {"number": 3},
        "history": history,
        "body": {"storage": {"value": "<p>Hello</p>", "representation": "storage"}},
    }


def test_owner_is_creator_and_contributors_are_publisher_names_in_order() -> None:
    page = ConfluencePageInput.from_api_payload(
        _payload(
            {
                "createdBy": {"displayName": "Ada Lovelace"},
                "contributors": {
                    "publishers": {
                        "users": [
                            {"displayName": "Grace Hopper"},
                            {"displayName": "Ada Lovelace"},
                            {"displayName": "  "},
                            {},
                        ]
                    }
                },
            }
        ),
        source_url=SOURCE_URL,
    )

    assert page.owner == "Ada Lovelace"
    assert page.contributors == ("Grace Hopper", "Ada Lovelace")


def test_missing_people_leave_owner_empty_and_contributors_empty() -> None:
    page = ConfluencePageInput.from_api_payload(_payload({}), source_url=SOURCE_URL)

    assert page.owner is None
    assert page.contributors == ()


def test_normalized_document_provenance_carries_owner_and_contributors() -> None:
    page = ConfluencePageInput.from_api_payload(
        _payload(
            {
                "createdBy": {"displayName": "Ada Lovelace"},
                "contributors": {"publishers": {"users": [{"displayName": "Grace Hopper"}]}},
            }
        ),
        source_url=SOURCE_URL,
    )

    document = ConfluencePageNormalizer().normalize(page)

    assert document.provenance.extra["page_owner"] == "Ada Lovelace"
    assert document.provenance.extra["page_contributors"] == ["Grace Hopper"]
