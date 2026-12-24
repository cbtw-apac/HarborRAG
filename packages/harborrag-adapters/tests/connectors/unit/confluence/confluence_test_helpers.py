"""Shared fake client, parser, and fixture builders for Confluence connector tests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harborrag_adapters.connectors.confluence import ConfluenceSpaceConfig
from harborrag_adapters.connectors.exceptions import ItemNotFoundError
from harborrag_core.domain.parser import ParsedDocument

CLOUD_BASE = "https://example.atlassian.net/wiki"
DC_BASE = "https://confluence.example.com"


class FakeConfluenceClient:
    def __init__(self) -> None:
        self.responses: dict[str, list[dict[str, Any]]] = {}
        self.downloads: dict[str, bytes] = {}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.not_found_v2: set[str] = set()
        self.users: dict[str, str] = {}
        self.user_errors: dict[str, list[Exception]] = {}
        self.responses["user/current"] = [{"accountId": "fake-user"}]

    def add(self, endpoint: str, *responses: dict[str, Any]) -> None:
        self.responses.setdefault(endpoint, []).extend(responses)

    def add_not_found_v2(self, endpoint: str) -> None:
        """Make ``get_json_v2(endpoint)`` raise 404, simulating a wrong-kind guess."""
        self.not_found_v2.add(endpoint)

    def add_user(self, account_id: str, display_name: str) -> None:
        """Register an account ID's display name for ``get_json("user", ...)`` lookups."""
        self.users[account_id] = display_name

    def add_user_error(self, account_id: str, error: Exception) -> None:
        """Queue one exception to raise on the next ``user`` lookup of this account ID."""
        self.user_errors.setdefault(account_id, []).append(error)

    def get_json(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append((endpoint, params))
        if endpoint == "user" and params and "accountId" in params:
            return self._lookup_user(params["accountId"])
        values = self.responses.get(endpoint)
        if not values:
            raise AssertionError(f"Unexpected Confluence endpoint: {endpoint}")
        return values.pop(0)

    def _lookup_user(self, account_id: str) -> dict[str, Any]:
        queued_errors = self.user_errors.get(account_id)
        if queued_errors:
            raise queued_errors.pop(0)
        if account_id not in self.users:
            raise AssertionError(f"Unexpected Confluence user lookup: {account_id}")
        return {"accountId": account_id, "displayName": self.users[account_id]}

    def get_json_v2(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append((f"v2:{endpoint}", params))
        if endpoint in self.not_found_v2:
            raise ItemNotFoundError(
                f"Confluence request failed with HTTP 404: {endpoint}",
                status_code=404,
                detail=endpoint,
            )
        values = self.responses.get(f"v2:{endpoint}")
        if not values:
            raise AssertionError(f"Unexpected Confluence v2 endpoint: {endpoint}")
        return values.pop(0)

    def download_bytes(self, url: str, *, max_bytes: int | None = None) -> bytes | None:
        del max_bytes
        return self.downloads.get(url)


class FakeAttachmentParser:
    def parse(self, parse_input) -> ParsedDocument:
        return ParsedDocument(
            content=f"parsed:{parse_input.filename}",
            parser_name="fake",
        )


def cloud_config(**overrides: Any) -> ConfluenceSpaceConfig:
    values = {
        "space_key": "ENG",
        "base_url": CLOUD_BASE,
        "token": "token",
        "email": "me@example.com",
        "requests_per_minute": 6000,
        "page_size": 2,
    }
    values.update(overrides)
    return ConfluenceSpaceConfig(**values)


def dc_config(**overrides: Any) -> ConfluenceSpaceConfig:
    values = {
        "space_key": "ENG",
        "base_url": DC_BASE,
        "token": "pat",
        "requests_per_minute": 6000,
        "page_size": 2,
    }
    values.update(overrides)
    return ConfluenceSpaceConfig(**values)


def light_content(
    content_id: str,
    title: str,
    labels: list[str] | None = None,
    *,
    space_key: str = "ENG",
) -> dict:
    return {
        "id": content_id,
        "title": title,
        "type": "page",
        "space": {"key": space_key},
        "metadata": {"labels": {"results": [{"name": name} for name in labels or []]}},
        "version": {"when": "2024-05-24T20:57:56.130Z"},
    }


def cloud_hit(content: dict) -> dict:
    """Wrap a content dict the way Cloud's general ``search`` endpoint does."""
    return {"content": content}


CLOUD_SPACE_ID = "999000"


def register_cloud_space(
    client: FakeConfluenceClient,
    *,
    space_key: str = "ENG",
    space_id: str = CLOUD_SPACE_ID,
) -> None:
    """Register the v2 space lookup ``_resolve_space_id`` makes, once per client."""
    if "v2:spaces" in client.responses:
        return
    client.add("v2:spaces", {"results": [{"id": space_id, "key": space_key}], "_links": {}})


@dataclass
class CloudItemOptions:
    """Optional knobs shared by a v2 page or blog post fixture."""

    labels: list[str] | None = None
    space_id: str = CLOUD_SPACE_ID
    space_key: str = "ENG"
    version_number: int = 1
    body: str = ""
    subtype: str | None = None
    author_id: str | None = None
    owner_id: str | None = None


@dataclass
class CloudPageOptions(CloudItemOptions):
    """Adds the hierarchy knobs only pages -- not blog posts -- have."""

    children: list[str] | None = None
    child_titles: dict[str, str] | None = None
    ancestors: list[str] | None = None
    ancestor_titles: dict[str, str] | None = None


def _cloud_item(content_id: str, title: str | None, options: CloudItemOptions) -> dict[str, Any]:
    """Build the common id/status/spaceId/version/body shape a v2 page or blog post shares."""
    item: dict[str, Any] = {
        "id": content_id,
        "status": "current",
        "spaceId": options.space_id,
        "version": {
            "number": options.version_number,
            "createdAt": "2024-05-24T20:57:56.130Z",
        },
        "body": {"storage": {"value": options.body}},
    }
    if title is not None:
        item["title"] = title
    if options.subtype is not None:
        item["subtype"] = options.subtype
    if options.author_id is not None:
        item["authorId"] = options.author_id
    if options.owner_id is not None:
        item["ownerId"] = options.owner_id
    return item


def add_cloud_page(
    client: FakeConfluenceClient,
    content_id: str,
    title: str | None,
    options: CloudPageOptions | None = None,
) -> None:
    """Register the v2 ``pages/{id}`` bundle ``_get_content_v2`` fetches for one page."""
    opts = options or CloudPageOptions()
    register_cloud_space(client, space_key=opts.space_key)
    page = _cloud_item(content_id, title, opts)
    client.add(f"v2:pages/{content_id}", page)
    client.add(
        f"v2:pages/{content_id}/ancestors",
        {"results": [{"id": aid, "type": "page"} for aid in opts.ancestors or []], "_links": {}},
    )
    for aid in opts.ancestors or []:
        # The hydration fetch _fetch_cloud_ancestors makes per ancestor.
        title_for = (opts.ancestor_titles or {}).get(aid, "")
        client.add(f"v2:pages/{aid}", {"id": aid, "title": title_for})
    titles = opts.child_titles or {}
    children_response = {
        "results": [
            {"id": cid, "title": titles[cid], "type": "page"}
            if cid in titles
            else {"id": cid, "type": "page"}
            for cid in opts.children or []
        ],
        "_links": {},
    }
    # Registered twice: ``_get_content_v2`` reads it once building the page
    # descriptor, and child traversal (``with_children``/``child_page_ids``)
    # reads it again as a separate, idempotent GET of the same real endpoint.
    client.add(f"v2:pages/{content_id}/children", children_response, dict(children_response))
    client.add(
        f"v2:pages/{content_id}/labels",
        {"results": [{"name": name} for name in opts.labels or []], "_links": {}},
    )


def stub_cloud_page_kind(client: FakeConfluenceClient, content_id: str = "1") -> None:
    """Register the minimal ``pages/{id}`` response the kind resolver probes first.

    ``fetch_comments``/``list_attachments`` resolve whether a content ID is a
    page or blog post before routing to ``pages/*`` or ``blogposts/*``; tests
    that call them directly (without ``get_content`` priming the cache) need
    this probe registered.
    """
    client.add(
        f"v2:pages/{content_id}",
        {"id": content_id, "spaceId": CLOUD_SPACE_ID, "version": {}, "body": {}},
    )


def add_cloud_blogpost(
    client: FakeConfluenceClient,
    content_id: str,
    title: str | None,
    options: CloudItemOptions | None = None,
) -> None:
    """Register the v2 ``blogposts/{id}`` bundle ``_get_content_v2`` fetches for one blog post.

    Also registers a 404 on ``pages/{id}`` -- the kind resolver tries that
    first (the common case) and falls back to ``blogposts/{id}`` on 404.
    """
    opts = options or CloudItemOptions()
    register_cloud_space(client, space_key=opts.space_key)
    client.add_not_found_v2(f"pages/{content_id}")
    post = _cloud_item(content_id, title, opts)
    client.add(f"v2:blogposts/{content_id}", post)
    client.add(
        f"v2:blogposts/{content_id}/labels",
        {"results": [{"name": name} for name in opts.labels or []], "_links": {}},
    )


def full_content(content_id: str = "1") -> dict:
    return {
        "id": content_id,
        "title": "Page One",
        "type": "page",
        "space": {"key": "ENG"},
        "version": {
            "number": 3,
            "when": "2024-05-24T20:57:56.130Z",
            "by": {"displayName": "Bob"},
        },
        "history": {
            "createdBy": {"displayName": "Alice"},
            "createdDate": "2023-01-01T00:00:00.000Z",
        },
        "metadata": {"labels": {"results": [{"name": "runbook"}]}},
        "body": {"export_view": {"value": "<p>Hello <b>World</b></p>"}},
        "ancestors": [{"id": "0", "title": "Root", "type": "page"}],
        "children": {"page": {"results": [{"id": "9", "title": "Child"}]}},
    }
