"""Whitebox unit tests for ConfluenceContentAPI comments/attachments/child-page pagination.

Data Center still answers through v1 ``content/{id}/child/*``, tested here with the
original start-offset pagination. Cloud's v1 equivalents answer 410 Gone, so Cloud
goes through the v2 ``pages/{id}/*`` endpoints with cursor pagination instead; those
get their own set of tests further down.
"""

from __future__ import annotations

import logging

import pytest
from confluence_test_helpers import (
    CLOUD_SPACE_ID,
    CloudPageOptions,
    FakeConfluenceClient,
    add_cloud_page,
    cloud_config,
    dc_config,
    register_cloud_space,
    stub_cloud_page_kind,
)

from harborrag_adapters.connectors.confluence.content import ConfluenceContentAPI
from harborrag_adapters.connectors.confluence.query import CONTENT_EXPAND
from harborrag_core.ingestion.connector_contracts import ConnectorQuery

pytestmark = [pytest.mark.unit, pytest.mark.whitebox]


def test_get_content_requests_v1_expand_on_data_center():
    client = FakeConfluenceClient()
    client.add("content/1", {"id": "1"})

    ConfluenceContentAPI(client, dc_config()).get_content("1")

    assert client.calls == [("content/1", {"expand": CONTENT_EXPAND})]


def test_fetch_comments_stops_on_short_final_page():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/comment",
        {"results": [{"id": "c1"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=2))

    comments = api.fetch_comments("1")

    assert [c["id"] for c in comments] == ["c1"]


def test_fetch_comments_paginates_across_multiple_pages():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/comment",
        {"results": [{"id": "c1"}, {"id": "c2"}]},
        {"results": [{"id": "c3"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=2))

    comments = api.fetch_comments("1")

    assert [c["id"] for c in comments] == ["c1", "c2", "c3"]


def test_fetch_comments_honors_server_clamped_page_limit():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/comment",
        {
            "results": [{"id": "c1"}, {"id": "c2"}],
            "size": 2,
            "limit": 2,
            "_links": {},
        },
        {"results": [{"id": "c3"}], "size": 1, "limit": 2, "_links": {}},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=100))

    comments = api.fetch_comments("1")

    assert [comment["id"] for comment in comments] == ["c1", "c2", "c3"]
    assert client.calls[1][1]["start"] == 2


def test_list_attachments_stops_on_short_final_page():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/attachment",
        {"results": [{"id": "a1"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=2))

    attachments = api.list_attachments("1")

    assert [a["id"] for a in attachments] == ["a1"]


def test_list_attachments_paginates_across_multiple_pages():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/attachment",
        {"results": [{"id": "a1"}, {"id": "a2"}]},
        {"results": [{"id": "a3"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=2))

    attachments = api.list_attachments("1")

    assert [a["id"] for a in attachments] == ["a1", "a2", "a3"]


def test_list_attachments_honors_server_clamped_page_limit():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/attachment",
        {
            "results": [{"id": "a1"}, {"id": "a2"}],
            "size": 2,
            "limit": 2,
            "_links": {"next": "/next"},
        },
        {"results": [{"id": "a3"}], "size": 1, "limit": 2, "_links": {}},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=100))

    attachments = api.list_attachments("1")

    assert [attachment["id"] for attachment in attachments] == ["a1", "a2", "a3"]
    assert client.calls[1][1]["start"] == 2


def test_fetch_comments_truncates_at_max_comments_without_fetching_next_page():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/comment",
        {"results": [{"id": "c1"}, {"id": "c2"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=2, max_comments=1))

    comments = api.fetch_comments("1")

    assert [c["id"] for c in comments] == ["c1"]
    assert len(client.calls) == 1


def test_list_attachments_truncates_at_max_attachments_without_fetching_next_page():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/attachment",
        {"results": [{"id": "a1"}, {"id": "a2"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=2, max_attachments=1))

    attachments = api.list_attachments("1")

    assert [a["id"] for a in attachments] == ["a1"]
    assert len(client.calls) == 1


def test_with_children_skips_duplicate_ids():
    api = ConfluenceContentAPI(FakeConfluenceClient(), dc_config())

    ids = list(
        api.with_children(["1", "1", "2"], ConnectorQuery(filters={"include_children": False}))
    )

    assert ids == ["1", "2"]


def test_child_page_ids_skips_already_seen_and_missing_ids():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/page",
        {"results": [{"id": "2"}, {}, {"id": "2"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=10))

    ids = list(api.child_page_ids("1", recursive=False, seen={"1"}))

    assert ids == ["2"]


def test_child_page_ids_non_recursive_does_not_descend():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/page",
        {"results": [{"id": "2"}]},
    )
    api = ConfluenceContentAPI(client, dc_config())

    ids = list(api.child_page_ids("1", recursive=False, seen=set()))

    assert ids == ["2"]
    assert ("content/2/child/page", None) not in [
        (c[0], c[1]) for c in client.calls if "start" not in (c[1] or {})
    ]


def test_child_page_ids_paginates_across_multiple_pages():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/page",
        {"results": [{"id": "2"}, {"id": "3"}]},
        {"results": [{"id": "4"}]},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=2))

    ids = list(api.child_page_ids("1", recursive=False, seen=set()))

    assert ids == ["2", "3", "4"]


def test_with_children_walks_every_child_of_each_root():
    client = FakeConfluenceClient()
    client.add("content/1/child/page", {"results": [{"id": "2"}, {"id": "3"}]})
    client.add("content/10/child/page", {"results": [{"id": "11"}, {"id": "12"}]})
    api = ConfluenceContentAPI(client, dc_config(page_size=10))

    ids = list(
        api.with_children(
            ["1", "10"],
            ConnectorQuery(filters={"include_children": True}, recursive=False),
        )
    )

    assert ids == ["1", "2", "3", "10", "11", "12"]


def test_config_no_longer_accepts_max_child_pages():
    with pytest.raises(TypeError, match="max_child_pages"):
        cloud_config(max_child_pages=1)


def test_child_page_ids_honors_server_clamped_page_limit():
    client = FakeConfluenceClient()
    client.add(
        "content/1/child/page",
        {
            "results": [{"id": "2"}, {"id": "3"}],
            "size": 2,
            "limit": 2,
            "_links": {"next": "/next"},
        },
        {"results": [{"id": "4"}], "size": 1, "limit": 2, "_links": {}},
    )
    api = ConfluenceContentAPI(client, dc_config(page_size=100))

    ids = list(api.child_page_ids("1", recursive=False, seen=set()))

    assert ids == ["2", "3", "4"]
    assert client.calls[1][1]["start"] == 2


# --- Cloud: v2 ``pages/{id}/*`` with cursor pagination ---------------------


def test_cloud_get_content_carries_real_space_id_and_created_date():
    """Regression guard: a page fetched by ID (not from search's cache) must
    still key its space node on the same numeric ``space.id`` a search-discovered
    page would carry, or the two split one real space into two graph nodes."""
    client = FakeConfluenceClient()
    client.add(
        "v2:spaces",
        {"results": [{"id": "999000", "key": "ENG"}], "_links": {}},
    )
    client.add(
        "v2:pages/1",
        {
            "id": "1",
            "title": "Page",
            "spaceId": "999000",
            "createdAt": "2024-01-01T00:00:00.000Z",
            "version": {"number": 1, "createdAt": "2024-05-24T20:57:56.130Z"},
            "body": {},
        },
    )
    client.add("v2:pages/1/ancestors", {"results": [], "_links": {}})
    client.add("v2:pages/1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/labels", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    content = api.get_content_descriptor("1")

    assert content["space"] == {"id": "999000", "key": "ENG"}
    assert content["history"]["createdDate"] == "2024-01-01T00:00:00.000Z"


def test_cloud_get_content_resolves_creator_and_editor_display_names():
    # v2 carries only account IDs (authorId); the creator (top-level
    # authorId) and the latest editor (version.authorId) are resolved
    # separately via the general (non-content-scoped) user lookup.
    client = FakeConfluenceClient()
    client.add_user("creator-1", "Alice")
    client.add_user("editor-1", "Bob")
    register_cloud_space(client)
    client.add(
        "v2:pages/1",
        {
            "id": "1",
            "title": "Page",
            "spaceId": CLOUD_SPACE_ID,
            "authorId": "creator-1",
            "createdAt": "2024-01-01T00:00:00.000Z",
            "version": {
                "number": 2,
                "authorId": "editor-1",
                "createdAt": "2024-06-01T00:00:00.000Z",
            },
            "body": {},
        },
    )
    client.add("v2:pages/1/ancestors", {"results": [], "_links": {}})
    client.add("v2:pages/1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/labels", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    content = api.get_content_descriptor("1")

    assert content["history"]["createdBy"] == {"displayName": "Alice"}
    assert content["version"]["by"] == {"displayName": "Bob"}


def test_cloud_fetch_comments_resolves_creator_display_name():
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add_user("commenter-1", "Carol")
    client.add(
        "v2:pages/1/footer-comments",
        {"results": [{"id": "c1", "authorId": "commenter-1"}], "_links": {}},
    )
    client.add("v2:footer-comments/c1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/inline-comments", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    comments = api.fetch_comments("1")

    assert comments[0]["history"]["createdBy"] == {"displayName": "Carol"}


def test_cloud_ancestors_are_hydrated_with_titles():
    # The ancestors endpoint itself returns only "id" (no "title"), unlike
    # v1's single expanded response -- without hydration, normalization's
    # _titled_ancestors drops every ancestor for having a blank title, even
    # though real ancestor IDs were returned.
    client = FakeConfluenceClient()
    add_cloud_page(
        client, "1", "Page", CloudPageOptions(ancestors=["0"], ancestor_titles={"0": "Root"})
    )
    api = ConfluenceContentAPI(client, cloud_config())

    content = api.get_content_descriptor("1")

    assert content["ancestors"] == [{"id": "0", "title": "Root", "type": "page"}]


def test_cloud_ancestors_keep_blank_title_when_hydration_404s():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page", CloudPageOptions(ancestors=["0"]))
    client.not_found_v2.add("pages/0")
    api = ConfluenceContentAPI(client, cloud_config())

    content = api.get_content_descriptor("1")

    assert content["ancestors"] == [{"id": "0", "title": "", "type": "page"}]


def test_cloud_descriptor_skips_paginating_children():
    # get_content_summary()/get_content_descriptor() never read the child
    # list (only load()'s get_content() does), so they must not pay for
    # fully paginating it -- one request per page of children, for every
    # discovered ID, that nothing downstream uses.
    client = FakeConfluenceClient()
    register_cloud_space(client)
    page = {"id": "1", "title": "Page", "spaceId": CLOUD_SPACE_ID, "version": {}, "body": {}}
    client.add("v2:pages/1", dict(page), dict(page))
    client.add("v2:pages/1/ancestors", {"results": [], "_links": {}}, {"results": [], "_links": {}})
    client.add("v2:pages/1/labels", {"results": [], "_links": {}}, {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    summary = api.get_content_summary("1")
    descriptor = api.get_content_descriptor("1")

    assert summary["children"]["page"]["results"] == []
    assert descriptor["children"]["page"]["results"] == []
    assert all("children" not in call[0] for call in client.calls)


def test_cloud_load_still_fetches_children():
    client = FakeConfluenceClient()
    add_cloud_page(
        client, "1", "Page", CloudPageOptions(children=["9"], child_titles={"9": "Child"})
    )
    api = ConfluenceContentAPI(client, cloud_config())

    content = api.get_content("1")

    assert content["children"]["page"]["results"] == [{"id": "9", "title": "Child", "type": "page"}]
    assert any(call[0] == "v2:pages/1/children" for call in client.calls)


def test_cloud_ancestors_request_uses_api_max_not_page_size():
    # v2's ancestors endpoint has no cursor continuation, only a ``limit``
    # cap -- bounding it by the configured page_size (here, 2) would
    # truncate the chain well before Atlassian's own cap.
    client = FakeConfluenceClient()
    register_cloud_space(client)
    client.add(
        "v2:pages/1",
        {"id": "1", "title": "Page", "spaceId": CLOUD_SPACE_ID, "version": {}, "body": {}},
    )
    client.add("v2:pages/1/ancestors", {"results": [], "_links": {}})
    client.add("v2:pages/1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/labels", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config(page_size=2))

    api.get_content_descriptor("1")

    ancestors_calls = [
        params for endpoint, params in client.calls if endpoint == "v2:pages/1/ancestors"
    ]
    assert len(ancestors_calls) == 1
    assert ancestors_calls[0] == {"limit": 250}


def test_cloud_ancestors_warns_when_chain_hits_api_limit(caplog):
    client = FakeConfluenceClient()
    register_cloud_space(client)
    client.add(
        "v2:pages/1",
        {"id": "1", "title": "Page", "spaceId": CLOUD_SPACE_ID, "version": {}, "body": {}},
    )
    client.add(
        "v2:pages/1/ancestors",
        {"results": [{"id": str(n), "type": "page"} for n in range(250)], "_links": {}},
    )
    for n in range(250):
        client.add(f"v2:pages/{n}", {"id": str(n), "title": f"Ancestor {n}"})
    client.add("v2:pages/1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/labels", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    with caplog.at_level(logging.WARNING, logger="harborrag.adapters.connectors.confluence"):
        content = api.get_content_descriptor("1")

    assert len(content["ancestors"]) == 250
    assert "possible truncation" in caplog.text


def test_cloud_list_attachments_carries_version_timestamp():
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add(
        "v2:pages/1/attachments",
        {
            "results": [
                {
                    "id": "a1",
                    "title": "notes.md",
                    "version": {"number": 2, "createdAt": "2024-06-01T00:00:00.000Z"},
                }
            ],
            "_links": {},
        },
    )
    api = ConfluenceContentAPI(client, cloud_config())

    attachments = api.list_attachments("1")

    assert attachments[0]["version"] == {"number": 2, "when": "2024-06-01T00:00:00.000Z"}


def test_cloud_fetch_comments_merges_footer_and_inline_pages():
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add("v2:pages/1/footer-comments", {"results": [{"id": "c1"}], "_links": {}})
    client.add("v2:footer-comments/c1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/inline-comments", {"results": [{"id": "c2"}], "_links": {}})
    client.add("v2:inline-comments/c2/children", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    comments = api.fetch_comments("1")

    assert [c["id"] for c in comments] == ["c1", "c2"]


def test_cloud_fetch_comments_keeps_creation_time_separate_from_latest_edit():
    # version.createdAt is when the *returned version* was created -- for an
    # edited comment that's the edit time, not the original creation time.
    # Inferred from v2's page schema (top-level createdAt vs version.createdAt);
    # unconfirmed for comments specifically, but strictly more correct than
    # collapsing both onto the edit time.
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add(
        "v2:pages/1/footer-comments",
        {
            "results": [
                {
                    "id": "c1",
                    "createdAt": "2024-01-01T00:00:00.000Z",
                    "version": {"number": 2, "createdAt": "2024-06-01T00:00:00.000Z"},
                }
            ],
            "_links": {},
        },
    )
    client.add("v2:footer-comments/c1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/inline-comments", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    comments = api.fetch_comments("1")

    assert comments[0]["history"]["createdDate"] == "2024-01-01T00:00:00.000Z"
    assert comments[0]["version"]["when"] == "2024-06-01T00:00:00.000Z"


def test_cloud_fetch_comments_includes_nested_replies():
    # v2 splits root comments from replies (``.../{id}/children``), unlike
    # v1's single ``depth=all`` expansion.
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add("v2:pages/1/footer-comments", {"results": [{"id": "c1"}], "_links": {}})
    client.add(
        "v2:footer-comments/c1/children",
        {"results": [{"id": "c1-1", "parentCommentId": "c1"}], "_links": {}},
    )
    client.add("v2:footer-comments/c1-1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/inline-comments", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    comments = api.fetch_comments("1")

    assert [(c["id"], c["parentId"]) for c in comments] == [("c1", None), ("c1-1", "c1")]


def test_cloud_fetch_comments_follows_cursor_across_pages():
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add(
        "v2:pages/1/footer-comments",
        {
            "results": [{"id": "c1"}],
            "_links": {"next": "/wiki/api/v2/pages/1/footer-comments?cursor=tok"},
        },
        {"results": [{"id": "c2"}], "_links": {}},
    )
    client.add("v2:footer-comments/c1/children", {"results": [], "_links": {}})
    client.add("v2:footer-comments/c2/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/inline-comments", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config())

    comments = api.fetch_comments("1")

    assert [c["id"] for c in comments] == ["c1", "c2"]


def test_cloud_fetch_comments_truncates_at_max_comments():
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add(
        "v2:pages/1/footer-comments",
        {"results": [{"id": "c1"}, {"id": "c2"}], "_links": {}},
    )
    client.add("v2:footer-comments/c1/children", {"results": [], "_links": {}})
    api = ConfluenceContentAPI(client, cloud_config(max_comments=1))

    comments = api.fetch_comments("1")

    assert [c["id"] for c in comments] == ["c1"]
    assert all("inline-comments" not in call[0] for call in client.calls)


def test_cloud_list_attachments_follows_cursor_across_pages():
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add(
        "v2:pages/1/attachments",
        {
            "results": [{"id": "a1", "title": "one.txt"}],
            "_links": {"next": "/wiki/api/v2/pages/1/attachments?cursor=tok"},
        },
        {"results": [{"id": "a2", "title": "two.txt"}], "_links": {}},
    )
    api = ConfluenceContentAPI(client, cloud_config())

    attachments = api.list_attachments("1")

    assert [a["id"] for a in attachments] == ["a1", "a2"]
    assert attachments[0]["title"] == "one.txt"


def test_cloud_list_attachments_truncates_at_max_attachments():
    client = FakeConfluenceClient()
    stub_cloud_page_kind(client)
    client.add(
        "v2:pages/1/attachments",
        {"results": [{"id": "a1"}, {"id": "a2"}], "_links": {}},
    )
    api = ConfluenceContentAPI(client, cloud_config(max_attachments=1))

    attachments = api.list_attachments("1")

    assert [a["id"] for a in attachments] == ["a1"]


def test_cloud_child_page_ids_follows_cursor_across_pages():
    client = FakeConfluenceClient()
    client.add(
        "v2:pages/1/children",
        {"results": [{"id": "2"}], "_links": {"next": "/wiki/api/v2/pages/1/children?cursor=tok"}},
        {"results": [{"id": "3"}], "_links": {}},
    )
    api = ConfluenceContentAPI(client, cloud_config())

    ids = list(api.child_page_ids("1", recursive=False, seen=set()))

    assert ids == ["2", "3"]
