"""Discovery names a page's owner by account ID, the same whichever way it found the page."""

from __future__ import annotations

from typing import Any

import pytest
from confluence_test_helpers import (
    CLOUD_SPACE_ID,
    CloudItemOptions,
    CloudPageOptions,
    FakeConfluenceClient,
    add_cloud_blogpost,
    add_cloud_page,
    cloud_config,
    cloud_hit,
    dc_config,
    light_content,
)

from harborrag_adapters.connectors.confluence import ConfluenceConnector
from harborrag_adapters.connectors.exceptions import FetchError
from harborrag_core.ingestion import AdmissionSnapshot, ChangeFingerprintBuilder
from harborrag_core.ingestion.connector_contracts import ConnectorQuery

pytestmark = pytest.mark.unit

ADA = "account-ada"
GRACE = "account-grace"


def _search_result(history: dict[str, Any] | None, *, content_type: str = "page") -> dict[str, Any]:
    """Return the v1-shaped hit Cloud's search gives for the page ``add_cloud_page`` registers."""
    content = light_content("1", "Runbook")
    content["type"] = content_type
    content["space"]["id"] = CLOUD_SPACE_ID
    content["version"]["number"] = 1
    content["ancestors"] = []
    if history is not None:
        content["history"] = history
    return content


def _found_by_search(content: dict[str, Any]) -> AdmissionSnapshot:
    client = FakeConfluenceClient()
    client.add("search", {"results": [cloud_hit(content)], "_links": {}})
    connector = ConfluenceConnector(cloud_config(), client=client)
    (record,) = connector.discover()
    return connector.describe(record).admission


def _found_by_id(client: FakeConfluenceClient) -> AdmissionSnapshot:
    connector = ConfluenceConnector(cloud_config(), client=client)
    query = ConnectorQuery(filters={"content_ids": ["1"], "include_children": False})
    (record,) = connector.discover(query)
    return connector.describe(record).admission


def _page_owned_by(account_id: str | None) -> FakeConfluenceClient:
    client = FakeConfluenceClient()
    client.add_user(ADA, "Ada Lovelace")
    client.add_user(GRACE, "Grace Hopper")
    add_cloud_page(client, "1", "Runbook", CloudPageOptions(owner_id=account_id))
    return client


def _key(admission: AdmissionSnapshot) -> str:
    return ChangeFingerprintBuilder().admission_change_key(snapshot=admission)


@pytest.mark.parametrize("account_id", [ADA, GRACE])
def test_search_and_explicit_id_discovery_give_one_page_one_key(account_id: str) -> None:
    """Different keys would make a page alternate between them and be fetched on every run."""
    searched = _found_by_search(
        _search_result({"ownedBy": {"accountId": account_id, "displayName": "Ada Lovelace"}})
    )
    requested = _found_by_id(_page_owned_by(account_id))

    assert searched.owner_account_id == requested.owner_account_id == account_id
    assert _key(searched) == _key(requested)


def test_transferring_a_page_changes_its_key_at_the_same_version() -> None:
    before = _found_by_id(_page_owned_by(ADA))
    after = _found_by_id(_page_owned_by(GRACE))

    assert before.source_version == after.source_version
    assert _key(before) != _key(after)


def test_discovery_does_not_need_the_name_of_the_owner() -> None:
    client = _page_owned_by(ADA)
    client.add_user_error(ADA, FetchError("unavailable", status_code=503))

    assert _key(_found_by_id(client)) == _key(_found_by_id(_page_owned_by(ADA)))
    assert [params for endpoint, params in client.calls if endpoint == "user"] == []


@pytest.mark.parametrize(
    "history",
    [None, {}, {"ownedBy": None}, {"ownedBy": {}}, {"ownedBy": {"accountId": " "}}],
)
def test_a_response_without_an_owner_gives_the_ownerless_key(
    history: dict[str, Any] | None,
) -> None:
    searched = _found_by_search(_search_result(history))

    assert searched.owner_account_id is None
    assert _key(searched) == _key(_found_by_id(_page_owned_by(None)))


def test_a_blog_post_has_no_owner_even_when_search_names_one() -> None:
    """The v2 API has no owner on blog posts, so a key with one would differ by discovery path."""
    client = FakeConfluenceClient()
    add_cloud_blogpost(client, "1", "Runbook", CloudItemOptions())
    searched = _found_by_search(
        _search_result({"ownedBy": {"accountId": ADA}}, content_type="blogpost")
    )

    assert searched.owner_account_id is None
    assert _key(searched) == _key(_found_by_id(client))


def _search_expansions(config: Any, endpoint: str) -> list[str]:
    client = FakeConfluenceClient()
    client.add(endpoint, {"results": [], "_links": {}})
    list(ConfluenceConnector(config, client=client).discover())
    (params,) = [params for called, params in client.calls if called == endpoint]
    assert params is not None
    return str(params["expand"]).split(",")


def test_only_cloud_search_requests_the_owner() -> None:
    """Data Center pages have no owner."""
    assert "content.history.ownedBy" in _search_expansions(cloud_config(), "search")
    data_center = _search_expansions(dc_config(), "content/search")
    assert not [field for field in data_center if "ownedBy" in field]
