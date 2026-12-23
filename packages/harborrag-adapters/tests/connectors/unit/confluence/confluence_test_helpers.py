"""Shared fake client, parser, and fixture builders for Confluence connector tests."""

from __future__ import annotations

from typing import Any

from harborrag_adapters.connectors.confluence import ConfluenceSpaceConfig
from harborrag_core.domain.parser import ParsedDocument

CLOUD_BASE = "https://example.atlassian.net/wiki"
DC_BASE = "https://confluence.example.com"


class FakeConfluenceClient:
    def __init__(self) -> None:
        self.responses: dict[str, list[dict[str, Any]]] = {}
        self.downloads: dict[str, bytes] = {}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.responses["user/current"] = [{"accountId": "fake-user"}]

    def add(self, endpoint: str, *responses: dict[str, Any]) -> None:
        self.responses.setdefault(endpoint, []).extend(responses)

    def get_json(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append((endpoint, params))
        values = self.responses.get(endpoint)
        if not values:
            raise AssertionError(f"Unexpected Confluence endpoint: {endpoint}")
        return values.pop(0)

    def get_json_v2(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append((f"v2:{endpoint}", params))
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


def add_cloud_page(
    client: FakeConfluenceClient,
    content_id: str,
    title: str | None,
    *,
    labels: list[str] | None = None,
    children: list[str] | None = None,
    ancestors: list[str] | None = None,
    space_id: str = CLOUD_SPACE_ID,
    space_key: str = "ENG",
    version_number: int = 1,
    body: str = "",
) -> None:
    """Register the v2 ``pages/{id}`` bundle ``_get_content_v2`` fetches for one page."""
    register_cloud_space(client, space_key=space_key)
    page: dict[str, Any] = {
        "id": content_id,
        "status": "current",
        "spaceId": space_id,
        "version": {"number": version_number, "createdAt": "2024-05-24T20:57:56.130Z"},
        "body": {"storage": {"value": body}},
    }
    if title is not None:
        page["title"] = title
    client.add(f"v2:pages/{content_id}", page)
    client.add(
        f"v2:pages/{content_id}/ancestors",
        {"results": [{"id": aid, "type": "page"} for aid in ancestors or []], "_links": {}},
    )
    children_response = {
        "results": [{"id": cid, "type": "page"} for cid in children or []],
        "_links": {},
    }
    # Registered twice: ``_get_content_v2`` reads it once building the page
    # descriptor, and child traversal (``with_children``/``child_page_ids``)
    # reads it again as a separate, idempotent GET of the same real endpoint.
    client.add(f"v2:pages/{content_id}/children", children_response, dict(children_response))
    client.add(
        f"v2:pages/{content_id}/labels",
        {"results": [{"name": name} for name in labels or []], "_links": {}},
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
