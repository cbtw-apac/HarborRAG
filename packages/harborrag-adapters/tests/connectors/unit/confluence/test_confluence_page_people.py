"""Owner and contributors are read from the page payload and kept on the document."""

from __future__ import annotations

from typing import Any

import pytest
from confluence_test_helpers import (
    CLOUD_BASE,
    CloudItemOptions,
    CloudPageOptions,
    FakeConfluenceClient,
    add_cloud_blogpost,
    add_cloud_page,
    cloud_config,
    dc_config,
)

from harborrag_adapters.connectors.confluence.content import ConfluenceContentAPI
from harborrag_adapters.connectors.confluence.normalization import (
    ConfluencePageInput,
    ConfluencePageNormalizer,
)
from harborrag_adapters.connectors.exceptions import (
    AuthorizationError,
    FetchError,
    ItemNotFoundError,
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


def test_dc_requests_contributor_expansion_and_never_infers_ownership() -> None:
    """Data Center still goes through v1 expand and never infers ownership from authorship."""
    client = FakeConfluenceClient()
    client.add("content/1", _payload({"createdBy": {"displayName": "Original Author"}}))
    api = ConfluenceContentAPI(client, dc_config())
    page = ConfluencePageInput.from_api_payload(api.get_content("1"), source_url=SOURCE_URL)

    params = client.calls[0][1]
    assert params is not None
    expansions = params["expand"].split(",")
    assert "history.ownedBy" not in expansions
    assert "history.contributors.publishers.users" in expansions
    assert page.owner is None


@pytest.mark.parametrize(
    "answer",
    [
        ItemNotFoundError("unknown account", status_code=404),
        AuthorizationError("may not read users", status_code=403),
        FetchError("bad request", status_code=400),
    ],
)
def test_an_owner_without_a_readable_name_is_not_shown_by_account_id(answer: Exception) -> None:
    """The account ID serves change detection only; it never stands in for the name."""
    client = FakeConfluenceClient()
    client.add_user_error("account-ada", answer)
    add_cloud_page(client, "1", "Runbook", CloudPageOptions(owner_id="account-ada"))
    content = ConfluenceContentAPI(client, cloud_config()).get_content("1")

    document = ConfluencePageNormalizer().normalize_payload(content, source_url=SOURCE_URL)

    assert content["history"]["ownedBy"] == {"accountId": "account-ada"}
    assert document.provenance.extra.get("page_owner") is None


@pytest.mark.parametrize("status_code", [429, 503])
def test_a_page_does_not_load_while_its_owner_cannot_be_looked_up(status_code: int) -> None:
    """Published without the owner, the page would count as unchanged and never get it."""
    client = FakeConfluenceClient()
    client.add_user_error("account-ada", FetchError("unavailable", status_code=status_code))
    add_cloud_page(client, "1", "Runbook", CloudPageOptions(owner_id="account-ada"))
    api = ConfluenceContentAPI(client, cloud_config())

    with pytest.raises(FetchError) as failed:
        api.get_content("1")

    assert failed.value.retryable


def test_cloud_page_contributors_come_from_every_version() -> None:
    """Cloud v2 has no contributor field, so each distinct version author counts once."""
    client = FakeConfluenceClient()
    client.add_user("alice-1", "Alice")
    client.add_user("bob-1", "Bob")
    add_cloud_page(client, "1", "Runbook", CloudPageOptions(version_number=4))
    client.add(
        "v2:pages/1/versions",
        {
            "results": [{"authorId": "alice-1"}, {"authorId": "bob-1"}],
            "_links": {"next": "/wiki/api/v2/pages/1/versions?cursor=tok"},
        },
        {"results": [{"authorId": "alice-1"}, {"authorId": None}], "_links": {}},
    )
    api = ConfluenceContentAPI(client, cloud_config())

    page = ConfluencePageInput.from_api_payload(api.get_content("1"), source_url=SOURCE_URL)

    assert page.contributors == ("Alice", "Bob")
    assert [params for endpoint, params in client.calls if endpoint == "v2:pages/1/versions"] == [
        {"sort": "modified-date", "limit": 250},
        {"sort": "modified-date", "limit": 250, "cursor": "tok"},
    ]


def test_cloud_contributor_whose_lookup_fails_is_asked_for_once() -> None:
    """Failed lookups are not cached, so repeated versions must not repeat the request."""
    client = FakeConfluenceClient()
    client.add_user_error("alice-1", FetchError("unavailable", status_code=503))
    add_cloud_page(client, "1", "Runbook", CloudPageOptions(version_number=3))
    client.add("v2:pages/1/versions", {"results": [{"authorId": "alice-1"}] * 3})
    api = ConfluenceContentAPI(client, cloud_config())

    page = ConfluencePageInput.from_api_payload(api.get_content("1"), source_url=SOURCE_URL)

    assert page.contributors == ()
    assert len([endpoint for endpoint, _ in client.calls if endpoint == "user"]) == 1


def test_cloud_blog_post_contributors_come_from_blog_post_versions() -> None:
    """Blog posts keep their versions under their own endpoint."""
    client = FakeConfluenceClient()
    client.add_user("alice-1", "Alice")
    add_cloud_blogpost(client, "1", "Weekly Update", CloudItemOptions(version_number=2))
    client.add("v2:blogposts/1/versions", {"results": [{"authorId": "alice-1"}]})
    api = ConfluenceContentAPI(client, cloud_config())

    page = ConfluencePageInput.from_api_payload(api.get_content("1"), source_url=SOURCE_URL)

    assert page.contributors == ("Alice",)


def test_cloud_unedited_page_names_its_author_without_reading_versions() -> None:
    """The page response already carries the author of its only version."""
    client = FakeConfluenceClient()
    client.add_user("alice-1", "Alice")
    add_cloud_page(client, "1", "Runbook")
    client.responses["v2:pages/1"][0]["version"]["authorId"] = "alice-1"
    api = ConfluenceContentAPI(client, cloud_config())

    page = ConfluencePageInput.from_api_payload(api.get_content("1"), source_url=SOURCE_URL)

    assert page.contributors == ("Alice",)
    assert all(endpoint != "v2:pages/1/versions" for endpoint, _ in client.calls)


def test_cloud_descriptor_does_not_read_versions() -> None:
    """Discovery never uses contributors, so it must not pay a request for them."""
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Runbook", CloudPageOptions(version_number=4))
    api = ConfluenceContentAPI(client, cloud_config())

    api.get_content_descriptor("1")

    assert all(endpoint != "v2:pages/1/versions" for endpoint, _ in client.calls)


def test_cloud_v2_page_resolves_current_owner_display_name() -> None:
    """Confirmed against a live Cloud response: v2 carries the current
    owner's account ID as ``ownerId`` (separate from ``authorId``, the
    creator) -- resolved to a display name the same way author names are."""
    client = FakeConfluenceClient()
    client.add_user("owner-1", "Ada Lovelace")
    add_cloud_page(client, "1", "Runbook", CloudPageOptions(owner_id="owner-1"))
    api = ConfluenceContentAPI(client, cloud_config())
    page = ConfluencePageInput.from_api_payload(api.get_content("1"), source_url=SOURCE_URL)

    assert page.owner == "Ada Lovelace"
