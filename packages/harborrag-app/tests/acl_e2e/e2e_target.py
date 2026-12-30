"""The target the HTTP end-to-end ACL suites run against: this process, or a running stack.

One suite serves both. In process, the app runs over the live canary world on disposable
PostgreSQL and Qdrant, behind proxies a test can cut. On a stack, requests go to
``HARBORRAG_E2E_API_URL`` with the keys ``harborrag acl canary-reset --yes`` wrote. A raw
key is never printed: every mapping that holds one is left out of each repr, and no
request, ID or message built here carries one. ``MATRIX_REQUESTS`` holds the one safe
request of each route for the leak matrix, so the matrix changes no state.

Typical usage example:

    client = target.client("eng.user")
    response = await client.get("/v1/me")
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol

import httpx

from harborrag_core.models.embed import EmbeddingInput
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    STALE_EMPLOYEES_TOKEN,
    TENANT_A,
)

REQUEST_TIMEOUT_SECONDS = 30.0
"""Read timeout of every request, so an event stream that stays open fails the cell."""
UNKNOWN_ID = "does-not-exist"
"""An ID no store holds, for every route that names an item it must not change."""
MATRIX_QUERY = "Canary document of source"
"""A query that holds no canary token and finds every canary document a key may read."""
FACET_FILTER: Mapping[str, object] = MappingProxyType(
    {"and": [{"field": "facet.skill", "op": "eq", "value": "python"}]}
)
"""A filter on a graph facet, which needs graph search; graph search is closed."""
INVISIBLE_TENANT = f"{TENANT_A}\u200b"
"""CANARY-TENANT-A with a zero-width space, refused after authentication."""


class E2eMode(StrEnum):
    """Where the suites send their requests."""

    IN_PROCESS = "in_process"
    STACK = "stack"


class Column(StrEnum):
    """Who sends a matrix request: each corpus key, no key, a bad key, or a foreign tenant."""

    NO_KEY = "no-key"
    BAD_KEY = "bad-key"
    HR = "hr.user"
    ENG = "eng.user"
    TENANT_B_USER = "tenantb.user"
    ADMIN = "acl.admin"
    NO_GROUP = "nogroup.user"
    SERVICE = "workflow.service"
    TENANT_B_AS_TENANT_A = "tenantb.user-names-tenant-a"


COLUMNS = tuple(Column)
"""Every column, in the order the expected-status rows list them."""
KEY_NAMES = tuple(key.name for key in CANARY_CORPUS.keys)
NEVER_FIND: Mapping[str, frozenset[str]] = MappingProxyType(
    {expected.key_name: expected.never_find for expected in CANARY_CORPUS.expected}
)
MUST_FIND: Mapping[str, frozenset[str]] = MappingProxyType(
    {expected.key_name: expected.must_find for expected in CANARY_CORPUS.expected}
)
ALL_CANARIES = frozenset(source.canary for source in CANARY_CORPUS.sources)
READABLE_SOURCES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        name: frozenset(source.key for source in CANARY_CORPUS.sources if source.canary in found)
        for name, found in MUST_FIND.items()
    }
)
"""The sources each corpus key reads, by key name, from the corpus's expected access."""
PROJECT_SOURCES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        project.key: frozenset(
            source.key for source in CANARY_CORPUS.sources if source.project_key == project.key
        )
        for project in CANARY_CORPUS.projects
    }
)
"""The sources of each corpus project, by project key."""
CONTENT_TOKENS = ALL_CANARIES | {STALE_EMPLOYEES_TOKEN}
"""Every token that marks document text: each source's canary and the superseded one."""
CANARY_TOKEN = re.compile(r"CANARY(?:-[A-Z]+)+")
"""A canary token matched whole, so CANARY-EMPLOYEES is not found inside CANARY-EMPLOYEES-SUPERSEDED."""


def column_key(column: Column) -> str | None:
    """Return the corpus key a column presents, or ``None`` when it presents none of them."""
    if column is Column.TENANT_B_AS_TENANT_A:
        return Column.TENANT_B_USER.value
    if column in {Column.NO_KEY, Column.BAD_KEY}:
        return None
    return column.value


def column_never_finds(column: Column) -> frozenset[str]:
    """Return the canary tokens no response to ``column`` may hold, the stale one included."""
    key = column_key(column)
    return (ALL_CANARIES if key is None else NEVER_FIND[key]) | {STALE_EMPLOYEES_TOKEN}


def canary_tokens(text: str) -> frozenset[str]:
    """Return every whole canary token in ``text``, such as ``CANARY-EMPLOYEES``."""
    return frozenset(CANARY_TOKEN.findall(text))


def content_tokens(text: str) -> frozenset[str]:
    """Return the corpus canary tokens in ``text``, the stale one included, not tenant IDs."""
    return canary_tokens(text) & CONTENT_TOKENS


def text_sources(text: str) -> frozenset[str]:
    """Return the corpus sources a text names, read from its own words, not from any ID."""
    return frozenset(SOURCE_IN_TEXT.findall(text))


def item_sources(operation: str, body: Mapping[str, object]) -> list[frozenset[str]]:
    """Return, one entry per result, the corpus sources each result of a success body names.

    A result is a search hit, the evidence read, a chat citation, a stored message's
    citation or a picker connection. A text result names the sources its own words name, so
    a result with no "of source <key>" phrase gives an empty set; a connection names its ID.

    Args:
        operation: The route name.
        body: The response body.

    Returns:
        The sources of each result, in body order; empty for a route that names none.
    """
    match operation:
        case "search":
            return [text_sources(str(hit["text"])) for hit in _items_of(body)]
        case "read_evidence":
            return [text_sources(str(body["text"]))]
        case "create_chat_completion":
            return _cited_sources(_list(body.get("citations")))
        case "list_conversation_messages":
            return _cited_sources(
                [cited for item in _items_of(body) for cited in _list(item["citations"])]
            )
        case "list_searchable_connections":
            return [frozenset({str(item["connection_id"])}) for item in _items_of(body)]
        case _:
            return []


def _items_of(body: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Return a page body's items."""
    return _list(body.get("items"))


def _list(value: object) -> list[Mapping[str, object]]:
    """Return ``value`` as a list of JSON objects, or an empty list for anything else."""
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _cited_sources(citations: list[Mapping[str, object]]) -> list[frozenset[str]]:
    """Return the sources each citation's snippet names, one entry per citation."""
    return [text_sources(str(cited["snippet"])) for cited in citations]


def leaked_tokens(column: Column, text: str) -> list[str]:
    """Return, sorted, the tokens in ``text`` that ``column`` must never find."""
    return sorted(canary_tokens(text) & column_never_finds(column))


@dataclass(frozen=True)
class ScopePick:
    """The corpus items a column names when a request needs one in scope or out of it.

    Attributes:
        source: A source the column's key reads; for a column with no grant, one of
            CANARY-TENANT-A's.
        other_source: A source the column's key never reads.
        project: A project the column's key reaches.
        other_project: A project the column's key does not reach.
    """

    source: str
    other_source: str
    project: str
    other_project: str


_TENANT_A_PICK = ScopePick("employees", "tenantb", PROJECT_A, PROJECT_B)
SCOPE_PICKS: Mapping[Column, ScopePick] = MappingProxyType(
    {
        Column.NO_KEY: _TENANT_A_PICK,
        Column.BAD_KEY: _TENANT_A_PICK,
        Column.HR: ScopePick("employees", "tech", PROJECT_A, PROJECT_INTERNAL),
        Column.ENG: ScopePick("tech", "employees", PROJECT_INTERNAL, PROJECT_B),
        Column.TENANT_B_USER: ScopePick("tenantb", "tech", PROJECT_B, PROJECT_A),
        Column.ADMIN: _TENANT_A_PICK,
        Column.NO_GROUP: _TENANT_A_PICK,
        Column.SERVICE: ScopePick("tech", "employees", PROJECT_A, PROJECT_INTERNAL),
        Column.TENANT_B_AS_TENANT_A: _TENANT_A_PICK,
    }
)
"""What each column names as in scope and out of scope.

``eng.user`` reaches project A only through the technical source and the internal
engineering project as a whole, so its out-of-scope project is TENANT-B's.
"""


@dataclass(frozen=True)
class MatrixRequest:
    """One request of the leak matrix, with ``{name}`` placeholders the target fills.

    Attributes:
        method: HTTP method.
        path: Path, with placeholders such as ``{project}``.
        body: JSON body, whose strings may hold placeholders; ``None`` sends none.
        params: Query parameters.
        headers: Headers besides the key's.
    """

    method: str
    path: str
    body: object = None
    params: Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)

    def filled(self, ids: Mapping[str, str]) -> MatrixRequest:
        """Return the request with every placeholder replaced from ``ids``."""
        return MatrixRequest(
            self.method,
            self.path.format_map(ids),
            _filled(self.body, ids),
            {name: value.format_map(ids) for name, value in self.params.items()},
            dict(self.headers),
        )


def _filled(value: object, ids: Mapping[str, str]) -> object:
    """Fill the placeholders of every string in a JSON value."""
    if isinstance(value, str):
        return value.format_map(ids)
    if isinstance(value, Mapping):
        return {name: _filled(item, ids) for name, item in value.items()}
    if isinstance(value, list):
        return [_filled(item, ids) for item in value]
    return value


def _get(path: str, **params: str) -> MatrixRequest:
    return MatrixRequest("GET", path, params=params)


def _send(method: str, path: str, body: object = None, **headers: str) -> MatrixRequest:
    return MatrixRequest(method, path, body, headers=headers)


_ADMIN = "/v1/admin"
_INGESTION = f"{_ADMIN}/ingestions/{UNKNOWN_ID}"
_SCHEDULE = f"{_ADMIN}/schedules/{UNKNOWN_ID}"
_CONNECTION = f"{_ADMIN}/projects/{{project_a}}/connections"
_SEARCH = {"query": MATRIX_QUERY, "top_k": 50}
_CHAT = {"message": MATRIX_QUERY, "stream": False}
_SOURCE_SCHEDULE = {
    "project_id": "{project_a}",
    "source_id": UNKNOWN_ID,
    "cron": "0 * * * *",
    "timezone": "UTC",
}

MATRIX_REQUESTS: Mapping[str, Mapping[str, MatrixRequest]] = MappingProxyType(
    {
        "healthz": {"plain": _get("/healthz")},
        "readyz": {"plain": _get("/readyz")},
        "_redirect_root": {"plain": _get("/")},
        "openapi": {"plain": _get("/openapi.json")},
        "swagger_ui_html": {"plain": _get("/docs")},
        "swagger_ui_redirect": {"plain": _get("/docs/oauth2-redirect")},
        "me": {"plain": _get("/v1/me")},
        "search": {
            "whole": _send("POST", "/v1/search", _SEARCH),
            "in_scope": _send("POST", "/v1/search", {**_SEARCH, "source_ids": ["{source}"]}),
            "out_of_scope": _send(
                "POST", "/v1/search", {**_SEARCH, "source_ids": ["{other_source}"]}
            ),
            "unknown": _send("POST", "/v1/search", {**_SEARCH, "project_ids": [UNKNOWN_ID]}),
            "graph": _send("POST", "/v1/search", {**_SEARCH, "filters": dict(FACET_FILTER)}),
        },
        "read_evidence": {
            "in_scope": _get("/v1/evidence/{evidence}"),
            "out_of_scope": _get("/v1/evidence/{other_evidence}"),
            "unknown": _get(f"/v1/evidence/{UNKNOWN_ID}"),
        },
        "list_searchable_connections": {
            "in_scope": _get("/v1/projects/{project}/connections"),
            "out_of_scope": _get("/v1/projects/{other_project}/connections"),
            "unknown": _get(f"/v1/projects/{UNKNOWN_ID}/connections"),
        },
        "create_chat_completion": {
            "whole": _send("POST", "/v1/chat/completions", _CHAT),
            "in_scope": _send(
                "POST", "/v1/chat/completions", {**_CHAT, "project_ids": ["{project}"]}
            ),
            "out_of_scope": _send(
                "POST", "/v1/chat/completions", {**_CHAT, "project_ids": ["{other_project}"]}
            ),
            "graph": _send(
                "POST", "/v1/chat/completions", {**_CHAT, "filters": dict(FACET_FILTER)}
            ),
        },
        "create_chat_session": {
            "unknown": _send("POST", "/v1/chat/sessions", {"project_id": UNKNOWN_ID})
        },
        "list_chat_sessions": {"plain": _get("/v1/chat/sessions")},
        "list_conversation_messages": {
            "hr_session": _get("/v1/chat/sessions/{hr_session}/messages"),
            "unknown": _get(f"/v1/chat/sessions/{UNKNOWN_ID}/messages"),
        },
        "create_user": {
            "duplicate": _send(
                "POST",
                f"{_ADMIN}/users",
                {"email": "acl.admin@example.com", "display_name": "Duplicate"},
            )
        },
        "list_users": {"plain": _get(f"{_ADMIN}/users")},
        "create_group": {"duplicate": _send("POST", f"{_ADMIN}/groups", {"name": "HR"})},
        "list_groups": {"plain": _get(f"{_ADMIN}/groups")},
        "delete_group": {"unknown": _send("DELETE", f"{_ADMIN}/groups/{UNKNOWN_ID}")},
        "add_member": {
            "duplicate": _send(
                "POST", f"{_ADMIN}/groups/{{hr_group}}/members", {"user_id": "{hr_user}"}
            )
        },
        "list_members": {"plain": _get(f"{_ADMIN}/groups/{{hr_group}}/members")},
        "remove_member": {
            "unknown": _send("DELETE", f"{_ADMIN}/groups/{UNKNOWN_ID}/members/{UNKNOWN_ID}")
        },
        "create_grant": {
            "duplicate": _send(
                "POST",
                f"{_ADMIN}/grants",
                {
                    "group_id": "{eng_group}",
                    "project_id": "{project_a}",
                    "source_id": "{tech_source}",
                    "role": "reader",
                },
            )
        },
        "list_grants": {"plain": _get(f"{_ADMIN}/grants")},
        "revoke_grant": {"unknown": _send("DELETE", f"{_ADMIN}/grants/{UNKNOWN_ID}")},
        "issue_key": {
            "unknown_owner": _send(
                "POST",
                f"{_ADMIN}/keys",
                {"user_id": "usr_" + "0" * 32, "name": "matrix-key", "expires_in_days": 1},
            )
        },
        "list_keys": {"plain": _get(f"{_ADMIN}/keys")},
        "revoke_key": {"unknown": _send("DELETE", f"{_ADMIN}/keys/{UNKNOWN_ID}")},
        "explain_access": {
            "plain": _get(
                f"{_ADMIN}/access/explain", user_id="{hr_user}", document_id="{employees_document}"
            )
        },
        "list_source_types": {"plain": _get(f"{_ADMIN}/source-types")},
        "list_connections": {"plain": _get(f"{_ADMIN}/connections")},
        "get_connection": {
            "in_scope": _get(f"{_CONNECTION}/employees"),
            "other_tenant": _get(f"{_ADMIN}/projects/{{project_b}}/connections/tenantb"),
        },
        "put_connection": {"bad_body": _send("PUT", f"{_CONNECTION}/{UNKNOWN_ID}", {})},
        "delete_connection": {"unknown": _send("DELETE", f"{_CONNECTION}/{UNKNOWN_ID}")},
        "test_connection": {"unknown": _send("POST", f"{_CONNECTION}/{UNKNOWN_ID}/test")},
        "list_projects": {"plain": _get(f"{_ADMIN}/projects")},
        "get_project": {
            "in_scope": _get(f"{_ADMIN}/projects/{{project_a}}"),
            "other_tenant": _get(f"{_ADMIN}/projects/{{project_b}}"),
        },
        "put_project": {
            "if_match_unknown": _send(
                "PUT",
                f"{_ADMIN}/projects/{UNKNOWN_ID}",
                {"project_name": "Matrix"},
                **{"If-Match": '"999"'},
            )
        },
        "delete_project": {"unknown": _send("DELETE", f"{_ADMIN}/projects/{UNKNOWN_ID}")},
        "start_ingestion": {
            "unknown_connection": _send(
                "POST",
                f"{_ADMIN}/ingestions",
                {"project_id": "{project_a}", "connection_id": UNKNOWN_ID},
            )
        },
        "list_ingestions": {"plain": _get(f"{_ADMIN}/ingestions")},
        "get_ingestion": {"unknown": _get(_INGESTION)},
        "list_ingestion_documents": {"unknown": _get(f"{_INGESTION}/documents")},
        "stream_ingestion": {"unknown": _get(f"{_INGESTION}/events")},
        "pause_ingestion": {"unknown": _send("POST", f"{_INGESTION}/pause")},
        "resume_ingestion": {"unknown": _send("POST", f"{_INGESTION}/resume")},
        "cancel_ingestion": {"unknown": _send("POST", f"{_INGESTION}/cancel")},
        "retry_ingestion_failures": {"unknown": _send("POST", f"{_INGESTION}/retry-failures")},
        "list_failures": {"plain": _get(f"{_ADMIN}/failures")},
        "retry_failures": {
            "empty_filter": _send(
                "POST",
                f"{_ADMIN}/failures/retry",
                {"filter": {"connection_ref": f"{{project_a}}/{UNKNOWN_ID}"}},
            )
        },
        "list_schedules": {"plain": _get(f"{_ADMIN}/schedules")},
        "get_schedule": {"unknown": _get(_SCHEDULE)},
        "create_schedule": {
            "unknown_connection": _send("POST", f"{_ADMIN}/schedules", _SOURCE_SCHEDULE)
        },
        "patch_schedule": {"unknown": _send("PATCH", _SCHEDULE, {"cron": "0 * * * *"})},
        "delete_schedule": {"unknown": _send("DELETE", _SCHEDULE)},
        "pause_schedule": {"unknown": _send("POST", f"{_SCHEDULE}/pause")},
        "resume_schedule": {"unknown": _send("POST", f"{_SCHEDULE}/resume")},
        "trigger_schedule": {"unknown": _send("POST", f"{_SCHEDULE}/trigger")},
        "read_settings": {"plain": _get(f"{_ADMIN}/settings")},
        "patch_settings": {
            "dry_run": MatrixRequest(
                "PATCH",
                f"{_ADMIN}/settings",
                {"chunking.max_tokens": 300},
                params={"dry_run": "true"},
                headers={"If-Match": "*"},
            )
        },
        "settings_schema": {"plain": _get(f"{_ADMIN}/settings/schema")},
    }
)
"""One safe request per route and target, by route name, then by target.

A target is the whole scope, an item in scope or out of it, an unknown item, another
tenant's item, hr.user's chat session, or the probed request that runs the use case without
changing state: a duplicate (409), an unknown reference (422), a precondition on an unknown
ID (412), a retry filter that matches nothing (409), a body the schema refuses (422), or a
dry run of a real change. No request names an existing record it could delete.
"""
UNKNOWN_SHAPED: Mapping[str, str] = MappingProxyType(
    {
        "hr_group": "grp_" + "0" * 32,
        "eng_group": "grp_" + "0" * 32,
        "hr_user": "usr_" + "0" * 32,
    }
)
"""An unknown ID shaped like each typed placeholder; the others take ``UNKNOWN_ID``."""
SESSION_QUESTION = "CANARY-EMPLOYEES"
"""What hr.user asks in its chat session, so the stored answer cites the EMPLOYEES canary."""
HR_SESSION_TITLE = "acl_e2e hr_session"
"""The title of hr.user's chat session for the matrix; a later run finds the session by it."""
HR_SESSION_ATTEMPTS = 3
"""How many times one run asks ``SESSION_QUESTION`` for an answer citing EMPLOYEES."""
SOURCE_IN_TEXT = re.compile(r"\bof source ([a-z]+)\b")
"""Where every corpus text names its source, such as "Ordinary note note-1.md of source employees"."""


def holds_employees_answer(messages: Sequence[Mapping[str, object]]) -> bool:
    """Tell whether a session ends with ``SESSION_QUESTION`` and an answer citing EMPLOYEES.

    Only such a session can serve the matrix's ``hr_session`` cell, which requires an EMPLOYEES
    citation. An answer made under other access than the reader has now reads back
    redacted: ``redacted`` true, no text and no citations. That happens to every stored
    answer once hr.user's scope changes, as when a canary reset recreates a missing
    source under a new ID, and to an answer stored before access control. Older turns
    may stay: each is redacted or cites only what the reader still reads.

    Args:
        messages: The session's messages, newest first, as the API lists them.

    Returns:
        True when the newest message is an unredacted answer citing an EMPLOYEES passage
        and the one before it is the question.
    """
    if len(messages) < 2:
        return False
    answer, question = messages[:2]
    cited = _cited_sources(_list(answer.get("citations")))
    return (
        (question.get("role"), question.get("content")) == ("user", SESSION_QUESTION)
        and answer.get("role") == "assistant"
        and not answer.get("redacted")
        and any("employees" in sources for sources in cited)
    )


@dataclass(frozen=True)
class References:
    """IDs the target looks up over HTTP once, as an admin and a TENANT-B reader would.

    Attributes:
        evidence_ids: The canary passage's evidence ID of each corpus source, by source key.
        document_ids: The canary document's ID of each corpus source, by source key.
        group_ids: Each CANARY-TENANT-A group's ID, by name.
        user_ids: Each CANARY-TENANT-A user's ID, by e-mail.
        hr_session_id: hr.user's chat session, which holds a question and a cited answer.
    """

    evidence_ids: Mapping[str, str]
    document_ids: Mapping[str, str]
    group_ids: Mapping[str, str]
    user_ids: Mapping[str, str]
    hr_session_id: str


class E2eStores(Protocol):
    """What a target reads and breaks outside HTTP: its stores, never through access."""

    async def point_count(self, tenant_id: str) -> int:
        """Return how many evidence points the tenant's collection holds."""
        ...

    async def sample_vector(self, tenant_id: str) -> tuple[str, tuple[float, ...]]:
        """Return the ID and dense vector of the tenant's point with the lowest ID."""
        ...

    async def audit_count(self, action: str | None = None) -> int:
        """Return how many audit rows hold ``action``, or all of them for ``None``."""
        ...

    def postgres_stopped(self) -> AbstractAsyncContextManager[None]:
        """Stop the permission store for the block, and bring it back after."""
        ...

    def qdrant_stopped(self) -> AbstractAsyncContextManager[None]:
        """Stop Qdrant for the block, and bring it back after."""
        ...

    def embedded_inputs(self) -> Sequence[EmbeddingInput] | None:
        """Return all embedding inputs so far, or ``None`` where they cannot be seen."""
        ...


class TransportFactory(Protocol):
    """Build the transport of one client, paced or not."""

    def __call__(self) -> httpx.AsyncBaseTransport:
        """Return a new transport."""
        ...


@dataclass(frozen=True)
class E2eEndpoint:
    """Where a target's clients send their requests, and how long the API may cache a key.

    Attributes:
        base_url: The API's base URL.
        transport: Builds the transport of each client.
        cache_ttl: The longest the API reuses a key's resolved context.
        burst_transport: Builds the transport of a client that is never held back;
            ``transport`` when ``None``.
    """

    base_url: str
    transport: TransportFactory
    cache_ttl: timedelta
    burst_transport: TransportFactory | None = None


@dataclass(frozen=True)
class Credentials:
    """The raw keys a target presents; never printed.

    Attributes:
        keys: The raw key of each corpus key, by key name.
        admin_keys: The raw key of each tenant's acting admin, by tenant ID.
    """

    keys: Mapping[str, str] = field(repr=False)
    admin_keys: Mapping[str, str] = field(repr=False)


class E2eTarget:
    """The app under test, its keys and IDs, and the stores the suites check and break.

    Args:
        mode: In process or on a stack.
        credentials: The raw keys the clients present.
        corpus_ids: The ID of each corpus project and source, by key.
        endpoint: Where the clients send their requests, and the API's cache TTL.
        stores: What the target reads and breaks outside HTTP.
    """

    def __init__(
        self,
        mode: E2eMode,
        credentials: Credentials,
        corpus_ids: CorpusIds,
        endpoint: E2eEndpoint,
        stores: E2eStores,
    ) -> None:
        """Keep a snapshot of the credentials and open clients on first use."""
        self.mode = mode
        self._keys = MappingProxyType(dict(credentials.keys))
        self._admin_keys = MappingProxyType(dict(credentials.admin_keys))
        self.project_ids = corpus_ids.project_ids
        self.source_ids = corpus_ids.source_ids
        self.cache_ttl = endpoint.cache_ttl
        self._endpoint = endpoint
        self._stores = stores
        self._clients: dict[tuple[str, str | None, str | None], httpx.AsyncClient] = {}
        self._references: References | None = None

    def __repr__(self) -> str:
        """Name the mode and the TTL, and no key."""
        return f"E2eTarget(mode={self.mode.value}, cache_ttl={self.cache_ttl})"

    @property
    def keys(self) -> Mapping[str, str]:
        """The raw key of each corpus key, by key name."""
        return self._keys

    @property
    def admin_keys(self) -> Mapping[str, str]:
        """The raw key of each tenant's acting admin, by tenant ID."""
        return self._admin_keys

    @property
    def stores(self) -> E2eStores:
        """What the target reads and breaks outside HTTP."""
        return self._stores

    @property
    def references(self) -> References:
        """The IDs ``look_up_references`` found."""
        if self._references is None:
            raise RuntimeError("look_up_references has not run")
        return self._references

    def client(
        self, key_name: str | None, *, raw_authorization: str | None = None
    ) -> httpx.AsyncClient:
        """Return the client that presents one key, kept open until the target closes.

        Args:
            key_name: A corpus key name, a tenant ID of ``admin_keys``, or ``None`` for
                no key.
            raw_authorization: The whole ``Authorization`` value to send instead.

        Returns:
            A client whose requests carry the key; it never follows a redirect.
        """
        return self._open(
            ("paced", key_name, raw_authorization),
            key_name,
            raw_authorization,
            self._endpoint.transport,
        )

    def burst_client(
        self, key_name: str | None, *, raw_authorization: str | None = None
    ) -> httpx.AsyncClient:
        """Return a client like ``client``'s that is never held back under a stack's rate.

        Args:
            key_name: As for ``client``.
            raw_authorization: As for ``client``.

        Returns:
            A client the target closes; only the rate test uses one.
        """
        factory = self._endpoint.burst_transport or self._endpoint.transport
        return self._open(
            ("burst", key_name, raw_authorization), key_name, raw_authorization, factory
        )

    def column_client(self, column: Column) -> httpx.AsyncClient:
        """Return the client a matrix column sends with."""
        if column is Column.BAD_KEY:
            return self.client(None, raw_authorization=f"Bearer {self.wrong_secret_key()}")
        return self.client(column_key(column))

    def column_headers(self, column: Column) -> dict[str, str]:
        """Return the headers a column adds to each request: the tenant it names, if any."""
        return {"X-Tenant-Id": TENANT_A} if column is Column.TENANT_B_AS_TENANT_A else {}

    async def send(
        self,
        column: Column,
        request: MatrixRequest,
        *,
        params: Mapping[str, str] | None = None,
        ids: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Send one matrix request as ``column``, its placeholders filled for that column.

        Args:
            column: Who sends it.
            request: The request, with placeholders.
            params: Query parameters added to the request's own.
            ids: The placeholder values; ``matrix_ids(column)`` when ``None``.

        Returns:
            The response, whatever its status.
        """
        filled = request.filled(self.matrix_ids(column) if ids is None else ids)
        return await self.column_client(column).request(
            filled.method,
            filled.path,
            json=filled.body,
            params={**filled.params, **(params or {})},
            headers={**filled.headers, **self.column_headers(column)},
        )

    def wrong_secret_key(self) -> str:
        """Return hr.user's key with the last character of its secret changed."""
        raw = self._keys["hr.user"]
        return raw[:-1] + ("B" if raw.endswith("A") else "A")

    def matrix_ids(self, column: Column) -> Mapping[str, str]:
        """Return every placeholder value of ``MATRIX_REQUESTS`` for one column."""
        pick = SCOPE_PICKS[column]
        references = self.references
        return {
            "source": self.source_ids[pick.source],
            "other_source": self.source_ids[pick.other_source],
            "project": self.project_ids[pick.project],
            "other_project": self.project_ids[pick.other_project],
            "evidence": references.evidence_ids[pick.source],
            "other_evidence": references.evidence_ids[pick.other_source],
            "project_a": self.project_ids[PROJECT_A],
            "project_b": self.project_ids[PROJECT_B],
            "tech_source": self.source_ids["tech"],
            "hr_group": references.group_ids["HR"],
            "eng_group": references.group_ids["Engineering"],
            "hr_user": references.user_ids["hr.user@example.com"],
            "employees_document": references.document_ids["employees"],
            "hr_session": references.hr_session_id,
        }

    def unknown_ids(self, column: Column) -> Mapping[str, str]:
        """Return the placeholders of ``matrix_ids`` mapped to IDs no store holds."""
        return {name: UNKNOWN_SHAPED.get(name, UNKNOWN_ID) for name in self.matrix_ids(column)}

    async def look_up_references(self) -> References:
        """Find the evidence, document, group, user and session IDs the requests name.

        Each canary passage is found by a key that reads it, and the groups and users by
        CANARY-TENANT-A's acting admin. hr.user's chat session is its newest one titled
        ``HR_SESSION_TITLE``, else a new one; no route deletes a session, so on a stack one
        run's session serves later runs while it stays on the first page of hr.user's list.

        Returns:
            The IDs, also kept for ``matrix_ids``.
        """
        evidence: dict[str, str] = {}
        documents: dict[str, str] = {}
        for source in CANARY_CORPUS.sources:
            reader = "tenantb.user" if source.key == "tenantb" else "acl.admin"
            hit = await self._canary_hit(reader, source.canary)
            evidence[source.key] = str(hit["evidence_id"])
            documents[source.key] = str(hit["document_id"])
        admin = self.client(TENANT_A)
        groups = {item["name"]: item["group_id"] for item in await list_items(admin, "groups")}
        users = {item["email"]: item["user_id"] for item in await list_items(admin, "users")}
        self._references = References(
            MappingProxyType(evidence),
            MappingProxyType(documents),
            MappingProxyType(groups),
            MappingProxyType(users),
            await self._hr_session(),
        )
        return self._references

    async def _hr_session(self) -> str:
        """Return hr.user's ``HR_SESSION_TITLE`` session once it ``holds_employees_answer``.

        Until it does, hr.user asks ``SESSION_QUESTION`` there again, at most
        ``HR_SESSION_ATTEMPTS`` times, so one answer that cites no EMPLOYEES passage does not
        stop the run. A run that stops here, on that or on a failed request, leaves the
        session for the next run to resume rather than one more session no run uses.

        Raises:
            LookupError: None of the answers cites an EMPLOYEES passage, so the
                ``hr_session`` cell could only fail with a false "lacks employees".
        """
        client = self.client("hr.user")
        session_id = await _suite_session(client)
        asked = 0
        while not await _session_holds_employees_answer(client, session_id):
            if asked == HR_SESSION_ATTEMPTS:
                raise LookupError(
                    f"hr.user asked {asked} times and got no answer citing an employees "
                    "passage, so the hr_session cell cannot be checked; check the stack's "
                    "chat model"
                )
            answered = await client.post(
                "/v1/chat/completions",
                json={"session_id": session_id, "message": SESSION_QUESTION, "stream": False},
            )
            answered.raise_for_status()
            asked += 1
        return session_id

    async def _canary_hit(self, key_name: str, token: str) -> Mapping[str, object]:
        """Return the search hit of ``key_name`` that holds ``token`` whole, not inside another."""
        response = await self.client(key_name).post(
            "/v1/search", json={"query": token, "top_k": 50}
        )
        response.raise_for_status()
        for hit in response.json()["items"]:
            if token in canary_tokens(hit["text"]):
                return dict(hit)
        raise LookupError(f"{key_name} found no passage of its own canary")

    async def point_count(self, tenant_id: str) -> int:
        """Return how many evidence points the tenant's collection holds."""
        return await self._stores.point_count(tenant_id)

    async def sample_vector(self, tenant_id: str) -> tuple[str, tuple[float, ...]]:
        """Return the ID and dense vector of the tenant's point with the lowest ID."""
        return await self._stores.sample_vector(tenant_id)

    async def audit_count(self, action: str | None = None) -> int:
        """Return how many audit rows hold ``action``, or all of them, read as the owner."""
        return await self._stores.audit_count(action)

    def postgres_stopped(self) -> AbstractAsyncContextManager[None]:
        """Cut the permission store's login, or stop the stack's PostgreSQL, for the block."""
        return self._stores.postgres_stopped()

    def qdrant_stopped(self) -> AbstractAsyncContextManager[None]:
        """Cut Qdrant for the block; in process only."""
        return self._stores.qdrant_stopped()

    def embedded_inputs(self) -> Sequence[EmbeddingInput] | None:
        """Return all embedding inputs so far in process, or ``None`` on a stack."""
        return self._stores.embedded_inputs()

    async def aclose(self) -> None:
        """Close every client the target opened."""
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            await client.aclose()

    def _open(
        self,
        cache_key: tuple[str, str | None, str | None],
        key_name: str | None,
        raw_authorization: str | None,
        transport: TransportFactory,
    ) -> httpx.AsyncClient:
        """Return the client kept under ``cache_key``, opening it on first use."""
        if (client := self._clients.get(cache_key)) is not None:
            return client
        headers: dict[str, str] = {}
        if raw_authorization is not None:
            headers["Authorization"] = raw_authorization
        elif key_name is not None:
            headers["Authorization"] = f"Bearer {self._raw_key(key_name)}"
        client = httpx.AsyncClient(
            transport=transport(),
            base_url=self._endpoint.base_url,
            headers=headers,
            follow_redirects=False,
            timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS),
        )
        self._clients[cache_key] = client
        return client

    def _raw_key(self, key_name: str) -> str:
        """Return the raw key of a corpus key name or of a tenant's acting admin."""
        if key_name in self._keys:
            return self._keys[key_name]
        return self._admin_keys[key_name]


@dataclass(frozen=True)
class CorpusIds:
    """The IDs the canary reset gave the corpus's projects and sources.

    Attributes:
        project_ids: ID of each corpus project, by project key.
        source_ids: ID of each corpus source, by source key.
    """

    project_ids: Mapping[str, str]
    source_ids: Mapping[str, str]


async def _suite_session(client: httpx.AsyncClient) -> str:
    """Return the newest ``HR_SESSION_TITLE`` session on the client's first page, else a new one."""
    listed = await client.get("/v1/chat/sessions")
    listed.raise_for_status()
    for item in listed.json()["items"]:
        if item["title"] == HR_SESSION_TITLE:
            return str(item["session_id"])
    created = await client.post("/v1/chat/sessions", json={"title": HR_SESSION_TITLE})
    created.raise_for_status()
    return str(created.json()["session_id"])


async def _session_holds_employees_answer(client: httpx.AsyncClient, session_id: str) -> bool:
    """Read one of the client's chat sessions and tell whether it ``holds_employees_answer``."""
    messages = await client.get(f"/v1/chat/sessions/{session_id}/messages")
    messages.raise_for_status()
    return holds_employees_answer(messages.json()["items"])


async def list_items(
    client: httpx.AsyncClient, collection: str, **params: str
) -> list[dict[str, str]]:
    """Return every item of one ``/v1/admin`` list, read page by page."""
    items: list[dict[str, str]] = []
    cursor: str | None = None
    while True:
        query = {**params, **({"cursor": cursor} if cursor else {})}
        response = await client.get(f"{_ADMIN}/{collection}", params=query)
        response.raise_for_status()
        page = response.json()
        items.extend(page["items"])
        cursor = page.get("next_cursor")
        if not cursor:
            return items


async def wait_for(
    condition: Callable[[], Awaitable[bool]], *, within: timedelta, what: str
) -> None:
    """Poll ``condition`` until it holds, failing once ``within`` has passed.

    Args:
        condition: Returns whether the awaited state holds.
        within: How long the state may take to hold.
        what: The awaited state, named in the failure.

    Raises:
        AssertionError: The state did not hold in time.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within.total_seconds()
    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            while loop.time() < deadline:
                if await condition():
                    # A probe may finish late even after it receives cancellation.
                    if loop.time() <= deadline:
                        return
                    break
                await asyncio.sleep(min(0.25, within.total_seconds() / 8))
    except TimeoutError:
        if not timeout.expired():
            raise
    raise AssertionError(f"{what} did not happen within {within}")
