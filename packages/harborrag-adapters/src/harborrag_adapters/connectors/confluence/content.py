"""Confluence content search and nested-resource traversal."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

from harborrag_adapters.connectors.exceptions import FetchError
from harborrag_adapters.connectors.policies.validation import truncate_with_limit
from harborrag_core.ingestion.connector_contracts import ConnectorQuery

from .client import ConfluenceClient
from .config import ConfluenceSpaceConfig
from .query import (
    CLOUD_SEARCH_EXPAND,
    COMMENT_EXPAND,
    CONTENT_EXPAND,
    DESCRIPTOR_EXPAND,
    build_search_params,
    extract_cursor,
    validate_content_id,
)

logger = logging.getLogger("harborrag.adapters.connectors.confluence")


class ConfluenceContentAPI:
    """Confluence content traversal and child-resource pagination.

    Args:
        client: Confluence client the operations run through.
        config: Validated space configuration.

    Attributes:
        client: Confluence client.
        config: Validated space configuration.
    """

    def __init__(self, client: ConfluenceClient, config: ConfluenceSpaceConfig) -> None:
        self.client = client
        self.config = config
        self._cloud_space_id: str | None = None

    def search(self, cql: str) -> Iterator[dict[str, Any]]:
        """Iterate CQL results across Cloud cursor and Data Center start paging."""
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            results, next_cursor = self.search_page(
                cql,
                cursor=cursor,
                limit=self.config.page_size,
            )
            yield from results
            if next_cursor is None:
                return
            if next_cursor in seen_cursors:
                raise FetchError("Confluence search pagination did not advance")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def search_page(
        self,
        cql: str,
        *,
        cursor: str | None,
        limit: int,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Fetch exactly one provider page using a durable opaque cursor.

        Discovery needs the version and hierarchy fields later used by ConfluenceDescriptorBuilder.
        Returning them with the search page avoids one additional content/{id} request for every
        result.
        """
        if limit < 1:
            raise ValueError("Confluence page limit must be positive")
        provider_limit = min(limit, self.config.page_size)
        cursor_token: str | None = None
        start = 0
        if cursor:
            kind, separator, value = cursor.partition(":")
            if not separator or kind not in {"cursor", "offset"}:
                raise ValueError("invalid Confluence discovery cursor")
            if len(value) > 4096 or any(ord(character) < 32 for character in value):
                raise ValueError("invalid Confluence discovery cursor")
            if kind == "cursor":
                cursor_token = value
            else:
                start = int(value)
                if start < 0:
                    raise ValueError("invalid Confluence discovery cursor")
        is_cloud = self.config.deployment.value == "cloud"
        params = build_search_params(
            cql=cql,
            limit=provider_limit,
            start=start,
            cursor=cursor_token,
            expand=CLOUD_SEARCH_EXPAND if is_cloud else DESCRIPTOR_EXPAND,
        )
        # Cloud's content-scoped ``content/search`` now answers 410 Gone, so
        # discovery goes through the general ``search`` endpoint instead; its
        # hits arrive wrapped in a ``content`` envelope that search_page's
        # caller doesn't expect, so unwrap it back to a plain content dict.
        # Data Center isn't affected by that Cloud-only retirement and keeps
        # using ``content/search`` directly.
        endpoint = "search" if is_cloud else "content/search"
        response = self.client.get_json(endpoint, params=params)
        raw_results = list(response.get("results", []))
        results = [item.get("content") or item for item in raw_results] if is_cloud else raw_results
        logger.debug(
            "Confluence search page fetched cursor_kind=%s start=%d records=%d",
            "cursor" if cursor_token is not None else "offset",
            start,
            len(results),
        )
        next_url = response.get("_links", {}).get("next")
        next_token = extract_cursor(next_url)
        if next_token:
            return results, f"cursor:{next_token}"
        if cursor_token is not None:
            return results, None
        if _has_next_page(response, results, provider_limit):
            return results, f"offset:{start + len(results)}"
        return results, None

    def get_content_summary(self, content_id: str) -> dict[str, Any]:
        """Fetch lightweight content metadata for explicit-ID discovery."""
        return self._fetch_content(content_id, with_body=False)

    def get_content(self, content_id: str) -> dict[str, Any]:
        """Fetch the fully expanded page/blogpost needed for loading."""
        return self._fetch_content(content_id, with_body=True)

    def get_content_descriptor(self, content_id: str) -> dict[str, Any]:
        """Fetch source-version, hierarchy, and retrieval metadata without body."""
        return self._fetch_content(content_id, with_body=False)

    def _fetch_content(self, content_id: str, *, with_body: bool) -> dict[str, Any]:
        content_id = validate_content_id(content_id)
        if self._is_cloud():
            return self._get_content_v2(content_id, with_body=with_body)
        return self.client.get_json(
            f"content/{content_id}",
            params={"expand": CONTENT_EXPAND if with_body else DESCRIPTOR_EXPAND},
        )

    def fetch_comments(self, content_id: str) -> list[dict[str, Any]]:
        """Fetch all comments for one content item, truncated to the configured cap."""
        if self._is_cloud():
            return self._fetch_comments_v2(content_id)
        return self._fetch_comments(content_id, expand=COMMENT_EXPAND)

    def list_comment_descriptors(
        self,
        content_id: str,
    ) -> list[dict[str, Any]]:
        """Fetch comment identities and versions without requesting comment bodies."""
        if self._is_cloud():
            return self._fetch_comments_v2(content_id)
        return self._fetch_comments(content_id, expand="history,version")

    def _fetch_comments(
        self,
        content_id: str,
        *,
        expand: str,
    ) -> list[dict[str, Any]]:
        content_id = validate_content_id(content_id)
        comments: list[dict[str, Any]] = []
        start = 0
        while True:
            response = self.client.get_json(
                f"content/{content_id}/child/comment",
                params={
                    "depth": "all",
                    "expand": expand,
                    "limit": self.config.page_size,
                    "start": start,
                },
            )
            results = response.get("results", [])
            logger.debug(
                "Confluence comments page fetched content_id=%s start=%d records=%d total=%s",
                content_id,
                start,
                len(results),
                response.get("total"),
            )
            truncated = truncate_with_limit(comments, results, limit=self.config.max_comments)
            if truncated or not _has_next_page(response, results, self.config.page_size):
                return comments
            start += len(results)

    def list_attachments(self, content_id: str) -> list[dict[str, Any]]:
        """Fetch attachment metadata for one content item, truncated to the configured cap."""
        content_id = validate_content_id(content_id)
        if self._is_cloud():
            attachments: list[dict[str, Any]] = []
            mapped = (
                _v1_attachment_from_v2(item)
                for item in self._paginate_v2(f"pages/{content_id}/attachments")
            )
            truncate_with_limit(attachments, mapped, limit=self.config.max_attachments)
            return attachments
        attachments = []
        start = 0
        while True:
            response = self.client.get_json(
                f"content/{content_id}/child/attachment",
                params={"limit": self.config.page_size, "start": start},
            )
            results = response.get("results", [])
            logger.debug(
                "Confluence attachments page fetched content_id=%s start=%d records=%d",
                content_id,
                start,
                len(results),
            )
            truncated = truncate_with_limit(attachments, results, limit=self.config.max_attachments)
            if truncated or not _has_next_page(response, results, self.config.page_size):
                return attachments
            start += len(results)

    def _is_cloud(self) -> bool:
        return self.config.deployment.value == "cloud"

    def _resolve_space_id(self) -> str:
        """Resolve and cache the configured space's numeric Cloud space ID.

        v2 content carries only a numeric ``spaceId``; comparing it against
        the configured ``space_key`` needs this one resolved and cached, since
        every item this connector touches lives in the same configured space.
        """
        if self._cloud_space_id is not None:
            return self._cloud_space_id
        response = self.client.get_json_v2("spaces", params={"keys": self.config.space_key})
        results = response.get("results") or []
        if not results:
            raise FetchError(f"Confluence space {self.config.space_key!r} not found")
        space_id = str(results[0].get("id") or "")
        self._cloud_space_id = space_id
        return space_id

    def _space_block(self, space_id: object) -> dict[str, Any]:
        """Build the ``space`` field ``validate_content`` and ``space_identity`` read.

        ``space_identity`` (the canonical graph's space-node key) prefers ``id``
        over ``key``, so this always carries the real numeric ID -- content
        found via search already carries it from Atlassian directly; a page
        fetched by ID without it would otherwise key its space node on the
        string ``space_key`` instead, splitting one space into two graph nodes.

        A mismatched space ID deliberately resolves ``key`` to a value that cannot
        equal the configured ``space_key``, preserving the cross-space guard
        without an extra lookup on the common (matching) path.
        """
        matches = str(space_id or "") == self._resolve_space_id()
        return {
            "id": str(space_id or ""),
            "key": self.config.space_key if matches else f"space-id:{space_id}",
        }

    def _paginate_v2(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield every result of a v2 list endpoint, following its cursor."""
        next_params = dict(params or {})
        next_params.setdefault("limit", self.config.page_size)
        while True:
            response = self.client.get_json_v2(endpoint, params=next_params)
            yield from response.get("results", [])
            next_url = response.get("_links", {}).get("next")
            cursor = extract_cursor(next_url)
            if not cursor:
                return
            next_params = {**(params or {}), "cursor": cursor, "limit": self.config.page_size}

    def _get_content_v2(self, content_id: str, *, with_body: bool) -> dict[str, Any]:
        """Fetch one Cloud page via v2 and shim it into the v1 content shape.

        Cloud's v1 ``content/{id}`` family answers 410 Gone; v2 splits what
        used to be one expanded response into separate page/ancestors/
        children/labels calls. ``history.createdDate`` survives (v2's
        ``createdAt``), but author/owner/contributor display names don't --
        v2 carries only account IDs, and callers already tolerate a page with
        no owner or contributors.
        """
        params = {"body-format": "storage"} if with_body else None
        page = self.client.get_json_v2(f"pages/{content_id}", params=params)
        ancestors = list(self._paginate_v2(f"pages/{content_id}/ancestors"))
        children = list(self._paginate_v2(f"pages/{content_id}/children"))
        labels = list(self._paginate_v2(f"pages/{content_id}/labels"))
        version = page.get("version") or {}
        body = page.get("body") or {}
        return {
            "id": str(page.get("id") or content_id),
            "type": "page",
            "status": page.get("status"),
            "title": page.get("title"),
            "space": self._space_block(page.get("spaceId")),
            "version": {
                "number": version.get("number"),
                "when": version.get("createdAt"),
            },
            "metadata": {"labels": {"results": labels}},
            "history": {"createdDate": page.get("createdAt")},
            "ancestors": [_v1_page_ref(item) for item in ancestors],
            "children": {"page": {"results": [_v1_page_ref(item) for item in children]}},
            "body": (
                {"storage": {"value": body.get("storage", {}).get("value", "")}}
                if with_body
                else {}
            ),
        }

    def _fetch_comments_v2(self, content_id: str) -> list[dict[str, Any]]:
        """Fetch footer and inline comments via v2 and shim them to the v1 shape."""
        comments: list[dict[str, Any]] = []
        for kind, endpoint in (
            ("PAGE_COMMENT", f"pages/{content_id}/footer-comments"),
            ("INLINE_COMMENT", f"pages/{content_id}/inline-comments"),
        ):
            if self.config.max_comments is not None and len(comments) >= self.config.max_comments:
                return comments
            mapped = (
                _v1_comment_from_v2(item, comment_kind=kind)
                for item in self._paginate_v2(endpoint, params={"body-format": "storage"})
            )
            truncate_with_limit(comments, mapped, limit=self.config.max_comments)
        return comments

    def with_children(
        self,
        content_ids: list[str],
        query: ConnectorQuery,
    ) -> Iterator[str]:
        """Yield requested content IDs followed by their child pages.

        Requesting a parent page brings its children along;
        ``include_children: false`` requests the listed pages alone.
        """
        include_children = bool(query.filters.get("include_children", True))
        seen: set[str] = set()
        for raw_content_id in content_ids:
            content_id = validate_content_id(raw_content_id)
            if content_id in seen:
                continue
            seen.add(content_id)
            yield content_id
            if include_children:
                yield from self.child_page_ids(
                    content_id,
                    recursive=query.recursive,
                    seen=seen,
                )

    def child_page_ids(
        self,
        content_id: str,
        *,
        recursive: bool,
        seen: set[str],
    ) -> Iterator[str]:
        """Traverse child page IDs iteratively.

        A page tree never leaves its space, so the configured space bounds the
        walk; callers cap the total through ``ConnectorQuery.limit``. An
        explicit stack replaces recursive generator delegation so a deep or
        broad page hierarchy cannot grow the Python call stack or raise
        RecursionError.
        """
        root_id = validate_content_id(content_id)
        stack = [root_id]
        while stack:
            current_id = stack.pop()
            for child in self._child_pages(current_id):
                child_id = str(child.get("id") or "")
                if not child_id:
                    continue
                child_id = validate_content_id(child_id)
                if child_id in seen:
                    continue
                seen.add(child_id)
                yield child_id
                if recursive:
                    stack.append(child_id)

    def complete_children(self, content: dict[str, Any]) -> dict[str, Any]:
        """Extend the expanded ``children.page`` list with its remaining pages.

        The expansion carries only the provider's first page of child pages,
        so a page with more children would otherwise report a partial list.

        The expansion's page size is the server's, not ``page_size``: with no limit reported, trust
        only its next link or total.
        """
        page = content.get("children", {}).get("page")
        if not isinstance(page, dict):
            return content
        results = list(page.get("results", []))
        if not _has_next_page(page, results, 0):
            return content
        content_id = validate_content_id(str(content.get("id") or ""))
        results.extend(self._child_pages(content_id, start=len(results)))
        return {**content, "children": {**content["children"], "page": {"results": results}}}

    def _child_pages(self, parent_id: str, *, start: int = 0) -> Iterator[dict[str, Any]]:
        """Yield one parent's direct child pages, following pagination lazily."""
        if self._is_cloud():
            yield from self._paginate_v2(f"pages/{parent_id}/children")
            return
        while True:
            response = self.client.get_json(
                f"content/{parent_id}/child/page",
                params={"limit": self.config.page_size, "start": start},
            )
            results = response.get("results", [])
            logger.debug(
                "Confluence child page fetched parent_id=%s start=%d records=%d",
                parent_id,
                start,
                len(results),
            )
            yield from results
            if not _has_next_page(response, results, self.config.page_size):
                return
            start += len(results)


def _has_next_page(
    response: dict[str, Any],
    results: list[dict[str, Any]],
    requested_limit: int,
) -> bool:
    """Honor provider paging metadata, including server-clamped limits."""
    if not results:
        return False
    next_url = response.get("_links", {}).get("next")
    if next_url:
        return True

    size = _integer(response.get("size"), default=len(results))
    start = _integer(response.get("start"), default=0)
    total = _integer(response.get("total"), default=None)
    if size is None:
        size = len(results)
    if start is None:
        start = 0
    if total is not None and start + size < total:
        return True

    page_limit = _integer(response.get("limit"), default=requested_limit)
    if page_limit is None:
        page_limit = requested_limit
    return page_limit > 0 and len(results) >= page_limit


def _v1_page_ref(item: dict[str, Any]) -> dict[str, Any]:
    """Shim a v2 ancestor/child entry into the v1 page-reference shape.

    v2 carries no title for either relation (only ``id``/``type``), unlike
    v1's ancestors/children.page, which always included one.
    """
    return {"id": str(item.get("id") or ""), "title": "", "type": item.get("type", "page")}


def _v1_attachment_from_v2(attachment: dict[str, Any]) -> dict[str, Any]:
    """Shim a v2 attachment into the v1 shape ``attachments.sources``/``processing`` read.

    ``version.when`` feeds both the change-detection hash (``_version``) and
    the reported upload timestamp (``_created_at``) in those modules.
    """
    version = attachment.get("version") or {}
    return {
        "id": str(attachment.get("id") or ""),
        "title": attachment.get("title") or "",
        "metadata": {"mediaType": attachment.get("mediaType") or ""},
        "extensions": {
            "fileId": attachment.get("fileId") or "",
            "fileSize": attachment.get("fileSize") or 0,
        },
        "_links": {"download": attachment.get("downloadLink") or ""},
        "version": {"number": version.get("number"), "when": version.get("createdAt")},
    }


def _v1_comment_from_v2(comment: dict[str, Any], *, comment_kind: str) -> dict[str, Any]:
    """Shim a v2 comment into the v1 shape ``mappers._comment_metadata`` already reads.

    v2 splits comments by kind across two endpoints instead of v1's single
    ``extensions.location`` flag, and carries only ``authorId`` (no display
    name) -- the author field degrades to ``None``, same as a page missing
    ``history.createdBy``.
    """
    version = comment.get("version") or {}
    body = comment.get("body") or {}
    return {
        "id": str(comment.get("id") or ""),
        "status": comment.get("status"),
        "body": {"storage": {"value": body.get("storage", {}).get("value", "")}},
        "history": {"createdBy": {}, "createdDate": version.get("createdAt")},
        "version": {"number": version.get("number"), "when": version.get("createdAt")},
        "extensions": {"location": "inline" if comment_kind == "INLINE_COMMENT" else "page"},
        "parentId": comment.get("parentCommentId"),
    }


def _integer(value: object, *, default: int | None) -> int | None:
    """Return integer pagination metadata without accepting booleans."""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, str)):
        try:
            return int(value)
        except ValueError:
            return default
    return default
