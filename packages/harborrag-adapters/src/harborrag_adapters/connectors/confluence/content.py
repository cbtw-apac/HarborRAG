"""Confluence content search and nested-resource traversal."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from harborrag_adapters.connectors.exceptions import (
    AuthorizationError,
    FetchError,
    ItemNotFoundError,
)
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

# v2 splits what v1's single ``content/{id}`` endpoint served for either
# content type into separate resource families keyed by this prefix.
_CLOUD_KIND_ENDPOINTS = {"page": "pages", "blogpost": "blogposts"}

# Atlassian's documented maximum for the v2 ancestors endpoint, which has no
# cursor continuation -- unlike every other v2 list endpoint here, there is no
# way to fetch an ancestor chain deeper than this in one connector.
_CLOUD_ANCESTORS_LIMIT = 250

_CLOUD_VERSIONS_LIMIT = 250
"""Atlassian's documented maximum page size for the v2 versions endpoints."""

_INLINE_COMMENTS = "inline-comments"
"""The v2 endpoint prefix of inline comments; footer comments have their own."""

_EMPTY_ADF = '{"type": "doc", "version": 1, "content": []}'
"""The ADF document of a page that has a title and no text."""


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
        self._cloud_content_kind: dict[str, str] = {}
        self._cloud_display_names: dict[str, str | None] = {}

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
        """Fetch comment identities and versions without requesting comment bodies.

        On Cloud the creator and creation time are left unset too: each would
        cost extra requests, and a failed one would stop discovery.
        """
        if self._is_cloud():
            return self._list_comment_descriptors_v2(content_id)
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
            kind_endpoint = self._cloud_kind_endpoint(content_id)
            return self._collect_v2(
                f"{kind_endpoint}/{content_id}/attachments",
                mapper=_v1_attachment_from_v2,
                limit=self.config.max_attachments,
            )
        attachments: list[dict[str, Any]] = []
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

    def _resolve_display_name(self, account_id: object) -> str | None:
        """Resolve a v2 account ID to its display name, cached per ID.

        v2 content carries only account IDs (``authorId``) -- never a
        display name -- unlike v1's expanded ``history.createdBy`` object.
        ``user`` is a general Confluence endpoint, not a content-scoped one
        (the same family as ``user/current``, already used for the
        credential check in ``connect()``), so it isn't affected by Cloud's
        v1 content API retirement.

        An unknown account, or a token that may not read users, is a completed
        answer: it is cached as nameless and the page still loads. Any other
        failure leaves this one use without a name.
        """
        try:
            return self._look_up_display_name(account_id)
        except FetchError:
            return None

    def _look_up_display_name(self, account_id: object) -> str | None:
        """Resolve an account ID like ``_resolve_display_name``, but raise on a failed lookup.

        A failure (429, 5xx after retries, ...) is not a completed lookup --
        caching it would pin this account as nameless for the connector's
        lifetime instead of retrying it on the next page/comment that
        references it.

        Raises:
            FetchError: The lookup failed without an answer about the account.
        """
        resolved_id = str(account_id or "").strip()
        if not resolved_id:
            return None
        if resolved_id in self._cloud_display_names:
            return self._cloud_display_names[resolved_id]
        try:
            response = self.client.get_json("user", params={"accountId": resolved_id})
        except (ItemNotFoundError, AuthorizationError):
            self._cloud_display_names[resolved_id] = None
            return None
        name = response.get("displayName")
        resolved_name = name.strip() or None if isinstance(name, str) else None
        self._cloud_display_names[resolved_id] = resolved_name
        return resolved_name

    def _author_block(self, account_id: object) -> dict[str, str]:
        """Build a v1-shaped ``{"displayName": ...}`` object, or empty if unresolved."""
        name = self._resolve_display_name(account_id)
        return {"displayName": name} if name else {}

    def _owner_block(self, account_id: object, *, with_name: bool) -> dict[str, str]:
        """Build the v1-shaped owner of a page.

        Change detection compares the account ID, so it is present even when the
        account has no name. A page published without its owner's name would count
        as unchanged from then on and never get it, so a lookup worth repeating
        fails the load instead, and the page is read again.

        Args:
            account_id: The page's ``ownerId``.
            with_name: Whether to look the name up; discovery compares only the ID.

        Raises:
            FetchError: The name lookup failed and may succeed when repeated.
        """
        owner_id = str(account_id or "").strip()
        if not owner_id:
            return {}
        owner = {"accountId": owner_id}
        if not with_name:
            return owner
        try:
            name = self._look_up_display_name(owner_id)
        except FetchError as error:
            if error.retryable:
                raise
            return owner
        return {**owner, "displayName": name} if name else owner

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
            next_params = {**next_params, "cursor": cursor}

    def _collect_v2[T](
        self,
        endpoint: str,
        *,
        mapper: Callable[[dict[str, Any]], T],
        limit: int | None,
    ) -> list[T]:
        """Paginate a v2 list endpoint through ``mapper``, truncated to ``limit``."""
        collected: list[T] = []
        mapped = (mapper(item) for item in self._paginate_v2(endpoint))
        truncate_with_limit(collected, mapped, limit=limit)
        return collected

    def _fetch_cloud_ancestors(self, kind_endpoint: str, content_id: str) -> list[dict[str, Any]]:
        """Fetch a page's full ancestor chain, root-first, nearest-parent last.

        Unlike every other v2 list endpoint, ancestors has no cursor
        continuation -- per Atlassian's spec, a batch is capped at ``limit``
        and holds the ancestors nearest to the requested ID; when a batch
        comes back exactly at ``limit``, further (more-root-ward) ancestors
        are fetched by re-calling this same endpoint with that batch's own
        first (highest) ancestor's ID, then prepending the new batch in
        front. A batch shorter than ``limit`` means the true root was
        reached. Ancestors are always pages, so every continuation call
        reuses the same ``pages`` prefix.
        """
        ancestors: list[dict[str, Any]] = []
        current_id = content_id
        seen_ids = {content_id}
        while True:
            response = self.client.get_json_v2(
                f"{kind_endpoint}/{current_id}/ancestors",
                params={"limit": _CLOUD_ANCESTORS_LIMIT},
            )
            batch = list(response.get("results", []))
            if not batch:
                break
            ancestors = batch + ancestors
            if len(batch) < _CLOUD_ANCESTORS_LIMIT:
                break
            first_id = str(batch[0].get("id") or "")
            if not first_id or first_id in seen_ids:
                logger.warning(
                    "Confluence ancestor chain continuation stalled, possible "
                    "truncation content_id=%s",
                    content_id,
                )
                break
            seen_ids.add(first_id)
            current_id = first_id
        return self._hydrate_ancestor_titles(ancestors)

    def _hydrate_ancestor_titles(self, ancestors: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fill in each ancestor's title with one ``pages/{id}`` request per ancestor.

        v2's ancestors endpoint returns only ``id`` -- no ``title`` -- unlike
        v1's single expanded response, which always included one.
        Normalization drops any ancestor whose title is blank
        (``_titled_ancestors``), so without this the whole ancestor chain --
        breadcrumb and the canonical ``ancestor_ids``/``ancestor_titles``
        pair alike -- would silently disappear despite valid IDs being
        returned. ``pages/{id}`` is confirmed (by a live Cloud response) to
        carry ``title``, so this hydrates one ancestor at a time rather than
        guessing at a bulk filter endpoint's semantics. Hierarchy is
        page-only, so every ancestor is itself a page.
        """
        hydrated: list[dict[str, Any]] = []
        for item in ancestors:
            ancestor_id = str(item.get("id") or "")
            if not ancestor_id:
                hydrated.append(item)
                continue
            try:
                page = self.client.get_json_v2(f"pages/{ancestor_id}")
            except ItemNotFoundError:
                hydrated.append(item)
                continue
            hydrated.append({**item, "title": page.get("title") or item.get("title")})
        return hydrated

    def _cloud_kind_endpoint(self, content_id: str) -> str:
        """Return the cached v2 resource prefix (``pages``/``blogposts``) for a content ID.

        Resolved as a side effect of ``get_content``/``get_content_descriptor``,
        which always run before comments or attachments are fetched for the
        same ID (see ``ConfluenceConnector.load``); falls back to resolving it
        directly for any caller that hasn't fetched the content yet.
        """
        kind = self._cloud_content_kind.get(content_id)
        if kind is None:
            kind, _ = self._resolve_cloud_content(content_id, params=None)
        return _CLOUD_KIND_ENDPOINTS[kind]

    def _resolve_cloud_content(
        self,
        content_id: str,
        *,
        params: dict[str, Any] | None,
    ) -> tuple[str, dict[str, Any]]:
        """Fetch a Cloud content ID, discovering whether it is a page or blog post.

        v2 splits v1's single ``content/{id}`` (any type) into separate
        ``pages/{id}`` and ``blogposts/{id}`` resources; callers only have an
        ID, so this tries the common case first and falls back on 404.
        """
        cached_kind = self._cloud_content_kind.get(content_id)
        kinds = (cached_kind,) if cached_kind else ("page", "blogpost")
        last_error: ItemNotFoundError | None = None
        for kind in kinds:
            try:
                payload = self.client.get_json_v2(
                    f"{_CLOUD_KIND_ENDPOINTS[kind]}/{content_id}",
                    params=params,
                )
            except ItemNotFoundError as exc:
                last_error = exc
                continue
            self._cloud_content_kind[content_id] = kind
            return kind, payload
        assert last_error is not None
        raise last_error

    def _get_content_v2(self, content_id: str, *, with_body: bool) -> dict[str, Any]:
        """Fetch one Cloud page or blog post via v2 and shim it into the v1 content shape.

        Cloud's v1 ``content/{id}`` family answers 410 Gone; v2 splits what
        used to be one expanded response into separate page/ancestors/
        children/labels calls, and pages from blog posts entirely -- blog
        posts have no ancestors or children. ``history.createdDate`` survives
        (v2's ``createdAt``), and the creator/latest-editor/current-owner
        display names are resolved from v2's ``authorId``/``version.authorId``/
        ``ownerId`` account IDs via the ``user`` endpoint. Contributors come
        from the version history. Contributors and the owner's name are
        fetched only when ``with_body`` is true: discovery never reads them.
        """
        params = {"body-format": "storage"} if with_body else None
        kind, item = self._resolve_cloud_content(content_id, params=params)
        kind_endpoint = _CLOUD_KIND_ENDPOINTS[kind]
        if kind == "page":
            ancestors = self._fetch_cloud_ancestors(kind_endpoint, content_id)
            # Only ``load()`` (``with_body=True``) reads the child list -- the
            # summary/descriptor paths (explicit-ID discovery, ``describe()``)
            # never look at it, so fully paginating it there would be pure
            # waste, one request per page of children, for every discovered ID.
            children = list(self._child_pages(content_id)) if with_body else []
        else:
            ancestors = []
            children = []
        labels = list(self._paginate_v2(f"{kind_endpoint}/{content_id}/labels"))
        version = item.get("version") or {}
        contributors = (
            self._cloud_contributors(kind_endpoint, content_id, version) if with_body else []
        )
        return {
            "id": str(item.get("id") or content_id),
            "type": kind,
            # v1 flags a live doc with ``subtype: "live"`` on an otherwise
            # ordinary ``type: "page"`` content item (see
            # ``_should_process_content``); carried through verbatim in case
            # v2 exposes the same field -- unconfirmed against a real live
            # doc response, so this is not a guaranteed rejection, only a
            # best-effort one that costs nothing if the field is absent.
            "subtype": item.get("subtype"),
            "status": item.get("status"),
            "title": item.get("title"),
            "space": self._space_block(item.get("spaceId")),
            "version": {
                "number": version.get("number"),
                "when": version.get("createdAt"),
                "by": self._author_block(version.get("authorId")),
            },
            "metadata": {"labels": {"results": labels}},
            "history": {
                "createdDate": item.get("createdAt"),
                "createdBy": self._author_block(item.get("authorId")),
                "ownedBy": self._owner_block(item.get("ownerId"), with_name=with_body),
                "contributors": {"publishers": {"users": contributors}},
            },
            "ancestors": [_v1_page_ref(ancestor) for ancestor in ancestors],
            "children": {"page": {"results": [_v1_page_ref(child) for child in children]}},
            "body": _v1_page_body(item.get("body") or {}) if with_body else {},
        }

    def _cloud_contributors(
        self,
        kind_endpoint: str,
        content_id: str,
        version: dict[str, Any],
    ) -> list[dict[str, str]]:
        """Return each distinct version author of a page or blog post, oldest first.

        v2 has no equivalent of v1's ``history.contributors``, but every
        version names its author. Content still at its first version is
        answered from ``version`` without a request. Accounts are deduplicated
        before the name lookup, which does not cache transient failures.
        """
        versions: Iterable[dict[str, Any]] = (
            [version]
            if version.get("number") == 1
            else self._paginate_v2(
                f"{kind_endpoint}/{content_id}/versions",
                params={"sort": "modified-date", "limit": _CLOUD_VERSIONS_LIMIT},
            )
        )
        account_ids = dict.fromkeys(str(entry.get("authorId") or "") for entry in versions)
        return [self._author_block(account_id) for account_id in account_ids]

    def _fetch_comments_v2(self, content_id: str) -> list[dict[str, Any]]:
        """Fetch footer and inline comments and their replies via v2, shimmed to the v1 shape."""
        comments: list[dict[str, Any]] = []
        mapped = (
            self._map_comment(comment, reply_prefix)
            for reply_prefix, comment in self._walk_comments(
                content_id, params={"body-format": "storage"}
            )
        )
        truncate_with_limit(comments, mapped, limit=self.config.max_comments)
        return comments

    def _list_comment_descriptors_v2(self, content_id: str) -> list[dict[str, Any]]:
        """List the same comments from the listing requests alone, without their bodies."""
        comments: list[dict[str, Any]] = []
        mapped = (
            _v1_comment_from_v2(comment, reply_prefix=reply_prefix, author={}, created_at=None)
            for reply_prefix, comment in self._walk_comments(content_id, params=None)
        )
        truncate_with_limit(comments, mapped, limit=self.config.max_comments)
        return comments

    def _walk_comments(
        self,
        content_id: str,
        *,
        params: dict[str, Any] | None,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Yield footer comments, then inline ones, each with its kind's v2 endpoint prefix."""
        kind_endpoint = self._cloud_kind_endpoint(content_id)
        for reply_prefix in ("footer-comments", _INLINE_COMMENTS):
            root_endpoint = f"{kind_endpoint}/{content_id}/{reply_prefix}"
            for comment in self._walk_comment_tree(root_endpoint, reply_prefix, params=params):
                yield reply_prefix, comment

    def _map_comment(self, comment: dict[str, Any], reply_prefix: str) -> dict[str, Any]:
        creator_id, created_at = self._resolve_comment_creation(comment, reply_prefix)
        return _v1_comment_from_v2(
            comment,
            reply_prefix=reply_prefix,
            author=self._author_block(creator_id),
            created_at=created_at,
        )

    def _resolve_comment_creation(
        self,
        comment: dict[str, Any],
        reply_prefix: str,
    ) -> tuple[str | None, str | None]:
        """Return a v2 comment's (creator account ID, creation time), not its latest edit.

        Confirmed against Atlassian's v2 schema: a comment carries neither a
        top-level ``authorId`` nor a top-level ``createdAt`` -- only
        ``version.authorId``/``version.createdAt``, the account and time of
        the *returned* version. For an unedited comment (version 1) that's
        already the creator and creation time, at no extra cost. For an
        edited one, both come from the comment's first version instead,
        fetched separately via ``.../versions`` -- sorted oldest first by
        default, so ``limit=1`` gets it without walking the whole edit
        history. When that version is unavailable, both are None: the returned
        version would name the last editor as the creator.
        """
        version = comment.get("version") or {}
        version_number = version.get("number")
        if not isinstance(version_number, int) or version_number <= 1:
            return version.get("authorId"), version.get("createdAt")
        comment_id = str(comment.get("id") or "")
        if not comment_id:
            return None, None
        try:
            response = self.client.get_json_v2(
                f"{reply_prefix}/{comment_id}/versions",
                params={"limit": 1},
            )
        except ItemNotFoundError:
            return None, None
        first_version: dict[str, Any] = next(iter(response.get("results") or []), {})
        return first_version.get("authorId"), first_version.get("createdAt")

    def _walk_comment_tree(
        self,
        root_endpoint: str,
        reply_prefix: str,
        *,
        params: dict[str, Any] | None,
    ) -> Iterator[dict[str, Any]]:
        """Yield a kind's root comments depth-first, interleaved with their replies.

        v2 splits root comments (``footer-comments``/``inline-comments``) from
        their replies (``.../{id}/children``), unlike v1's single
        ``depth=all`` expansion. A stack of lazy page iterators -- rather than
        recursive generator delegation -- keeps pagination lazy, so
        ``max_comments`` still stops fetching early, without risking
        RecursionError on a deep reply chain.
        """
        stack: list[Iterator[dict[str, Any]]] = [self._paginate_v2(root_endpoint, params=params)]
        while stack:
            comment = next(stack[-1], None)
            if comment is None:
                stack.pop()
                continue
            yield comment
            comment_id = comment.get("id")
            if comment_id:
                stack.append(self._replies(reply_prefix, comment_id, params=params))

    def _replies(
        self,
        reply_prefix: str,
        comment_id: str,
        *,
        params: dict[str, Any] | None,
    ) -> Iterator[dict[str, Any]]:
        """Yield a comment's direct replies, or none when it was deleted during the load."""
        try:
            yield from self._paginate_v2(f"{reply_prefix}/{comment_id}/children", params=params)
        except ItemNotFoundError:
            return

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
        """Yield one parent's direct child pages, following pagination lazily.

        Blog posts have no v2 children resource at all (confirmed against
        the v2 OpenAPI spec -- only ``pages/{id}/children`` exists), so a
        blog post parent yields nothing instead of requesting an endpoint
        that doesn't exist for it. Resolving the kind here is a cache hit in
        the real discovery path: every ID this walks was already recorded
        (and so already kind-resolved) before being handed back for its own
        children.

        v2 lists archived children next to current ones and has no filter for
        them, so they are dropped here.
        """
        if self._is_cloud():
            if self._cloud_kind_endpoint(parent_id) == _CLOUD_KIND_ENDPOINTS["page"]:
                for child in self._paginate_v2(f"pages/{parent_id}/children"):
                    if child.get("status", "current") == "current":
                        yield child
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

    Preserves the title when v2 supplies one; falls back to empty only when
    it doesn't, rather than discarding real data the provider did return.
    """
    return {
        "id": str(item.get("id") or ""),
        "title": item.get("title") or "",
        "type": item.get("type", "page"),
    }


def _v1_page_body(body: dict[str, Any]) -> dict[str, Any]:
    """Shim a v2 body into the v1 shape, with an empty ADF document for a page without text.

    The normalizer rejects a blank storage body but accepts an empty ADF one.
    A response with no storage value is incomplete, so it stays blank and is rejected.
    """
    storage = body.get("storage", {}).get("value")
    if isinstance(storage, str) and not storage.strip():
        return {"atlas_doc_format": {"value": _EMPTY_ADF}}
    return {"storage": {"value": storage or ""}}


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


def _v1_comment_from_v2(
    comment: dict[str, Any],
    *,
    reply_prefix: str,
    author: dict[str, str],
    created_at: str | None,
) -> dict[str, Any]:
    """Shim a v2 comment into the v1 shape ``mappers._comment_metadata`` already reads.

    v2 splits comments by kind across two endpoints instead of v1's single
    ``extensions.location`` flag. Confirmed against Atlassian's v2 schema: a
    comment carries no top-level ``authorId``/``createdAt`` at all -- only
    ``version.authorId``/``version.createdAt``, the account and time of the
    *returned* version, which is the latest edit once the comment has been
    edited. ``author``/``created_at`` are the caller's already-resolved
    values (``_resolve_comment_creation``), from the comment's first version
    when it has more than one.
    """
    version = comment.get("version") or {}
    body = comment.get("body") or {}
    return {
        "id": str(comment.get("id") or ""),
        "status": comment.get("status"),
        "body": {"storage": {"value": body.get("storage", {}).get("value", "")}},
        "history": {"createdBy": author, "createdDate": created_at},
        "version": {"number": version.get("number"), "when": version.get("createdAt")},
        "extensions": {"location": "inline" if reply_prefix == _INLINE_COMMENTS else "page"},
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
