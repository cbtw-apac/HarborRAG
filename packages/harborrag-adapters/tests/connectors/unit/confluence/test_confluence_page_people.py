"""Owner and contributors are read from the page payload and kept on the document."""

from __future__ import annotations

from typing import Any

import pytest
from confluence_test_helpers import CLOUD_BASE, FakeConfluenceClient, cloud_config, dc_config

from harborrag_adapters.connectors.confluence.content import ConfluenceContentAPI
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


def test_transferred_owner_and_unique_publishers_in_api_order() -> None:
    """Prefer the current owner and deduplicate trimmed names in publication order."""
    page = ConfluencePageInput.from_api_payload(
        _payload(
            {
                "createdBy": {"displayName": "Original Author"},
                "ownedBy": {"displayName": " Ada Lovelace "},
                "contributors": {
                    "publishers": {
                        "users": [
                            {"displayName": "Grace Hopper"},
                            {"displayName": "Ada Lovelace"},
                            {"displayName": " Grace Hopper "},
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
    """Allow a page with no visible history."""
    page = ConfluencePageInput.from_api_payload(_payload({}), source_url=SOURCE_URL)

    assert page.owner is None
    assert page.contributors == ()


def test_normalized_document_provenance_carries_owner_and_contributors() -> None:
    """Persist the selected names in canonical provenance."""
    page = ConfluencePageInput.from_api_payload(
        _payload(
            {
                "createdBy": {"displayName": "Original Author"},
                "ownedBy": {"displayName": " Ada Lovelace "},
                "contributors": {"publishers": {"users": [{"displayName": "Grace Hopper"}]}},
            }
        ),
        source_url=SOURCE_URL,
    )

    document = ConfluencePageNormalizer().normalize(page)

    assert document.provenance.extra["page_owner"] == "Ada Lovelace"
    assert document.provenance.extra["page_contributors"] == ["Grace Hopper"]


@pytest.mark.parametrize("cloud", [True, False])
def test_content_expansions_and_missing_ownership(cloud: bool) -> None:
    """Request ownership on Cloud and never infer ownership from authorship."""
    client = FakeConfluenceClient()
    client.add("content/1", _payload({"createdBy": {"displayName": "Original Author"}}))
    api = ConfluenceContentAPI(client, cloud_config() if cloud else dc_config())
    page = ConfluencePageInput.from_api_payload(api.get_content("1"), source_url=SOURCE_URL)

    params = client.calls[0][1]
    assert params is not None
    expansions = params["expand"].split(",")
    assert ("history.ownedBy" in expansions) == cloud
    assert "history.contributors.publishers.users" in expansions
    assert page.owner is None
