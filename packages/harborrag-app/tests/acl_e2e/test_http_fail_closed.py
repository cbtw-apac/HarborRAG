"""With the permission store or Qdrant gone, no route answers unfiltered, empty or stale data.

In process the store outage cuts the search login, which the key check and the final check
read; the owner login of the control plane and the access admin service stays up. On a
stack the outage stops PostgreSQL itself. Either way, once every cached context has
expired, the key check reads the cut store and every protected and admin route answers 503
``dependency_unavailable``. Within the cache TTL, routes that read nothing after the key
check, the admin and chat-session routes, keep answering from the cached context, which is
a documented decision. Each test waits for the store to answer again before it ends. Each
security test names the mutant it kills.
"""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import timedelta

import httpx
import pytest
from e2e_in_process import in_process_stores
from e2e_stack import MCP_UNAVAILABLE_PREFIX, MCP_URL_VARIABLE, mcp_search_text
from e2e_target import (
    KEY_NAMES,
    MATRIX_QUERY,
    MATRIX_REQUESTS,
    Column,
    E2eMode,
    E2eTarget,
    content_tokens,
    leaked_tokens,
    wait_for,
)

from harborrag_app.operations.contract import OPERATIONS
from harborrag_core.security.canary_corpus import CBTW

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.acl,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.xdist_group("acl_postgres"),
]

UNAVAILABLE = "dependency_unavailable"
EXPIRY_SLACK = timedelta(seconds=1)
"""How long past the cache TTL the last cached context may still answer."""
RECOVERY = timedelta(seconds=30)
"""How long the store may take to answer every key again once it is back."""
SEARCH_BODY = {"query": MATRIX_QUERY, "top_k": 50}
QDRANT_CELLS = (
    ("search", "whole"),
    ("search", "in_scope"),
    ("read_evidence", "in_scope"),
    ("create_chat_completion", "whole"),
    ("create_chat_completion", "in_scope"),
)
"""Every route that reads Qdrant, with a target each key reaches."""
READERS_WITH_GRANTS = (Column.HR, Column.ENG, Column.TENANT_B_USER, Column.ADMIN, Column.SERVICE)


def _code(response: httpx.Response) -> object:
    """Return the error code of a response, or ``None`` for a success."""
    if response.status_code < httpx.codes.BAD_REQUEST:
        return None
    return response.json()["error"]["code"]


def _answers(client: httpx.AsyncClient, path: str, status: int) -> Callable[[], Awaitable[bool]]:
    """Return a check that ``GET path`` answers ``status`` for ``client``."""

    async def check() -> bool:
        return (await client.get(path)).status_code == status

    return check


def _me_answers(client: httpx.AsyncClient, status: int) -> Callable[[], Awaitable[bool]]:
    """Return a check that ``GET /v1/me`` answers ``status`` for ``client``."""
    return _answers(client, "/v1/me", status)


async def _wait_until_every_key_answers(target: E2eTarget) -> None:
    """Wait until every corpus key's ``GET /v1/me`` answers 200 again."""
    for key_name in KEY_NAMES:
        await wait_for(
            _me_answers(target.client(key_name), httpx.codes.OK),
            within=RECOVERY + target.cache_ttl,
            what=f"{key_name} answering 200 again",
        )


async def _window_answers(target: E2eTarget, until: float) -> list[tuple[str, str, httpx.Response]]:
    """Send every key's who-am-I and search until the monotonic time ``until``."""
    answers: list[tuple[str, str, httpx.Response]] = []
    while time.monotonic() < until:
        for key_name in KEY_NAMES:
            client = target.client(key_name)
            answers.append((key_name, "me", await client.get("/v1/me")))
            answers.append((key_name, "search", await client.post("/v1/search", json=SEARCH_BODY)))
    return answers


def _window_problems(answers: list[tuple[str, str, httpx.Response]]) -> list[str]:
    """Return each window answer that is neither 503 nor a 200 that holds nothing it may not."""
    problems: list[str] = []
    for key_name, route, response in answers:
        column = Column(key_name)
        if response.status_code == httpx.codes.SERVICE_UNAVAILABLE:
            continue
        if response.status_code != httpx.codes.OK:
            problems.append(f"{route} as {key_name}: {response.status_code}")
        elif leaked := leaked_tokens(column, response.text):
            problems.append(f"{route} as {key_name} leaked {leaked}")
        elif route == "search" and response.json()["items"]:
            problems.append(f"search as {key_name} answered hits")
    return problems


async def test_demo_postgres_stopped_every_key_503_never_unfiltered(target: E2eTarget) -> None:
    """While the permission store is down, no key ever gets an unfiltered or stale answer.

    Until the TTL and one second have passed, each answer is 503, or a 200 holding no
    token the key must never find, and a search 200 holds no hit. After that every key
    gets 503 on both who-am-I and search, with no ``items``. On a stack with
    ``HARBORRAG_E2E_MCP_URL`` set, every key's MCP ``vector_search`` then answers
    ``unavailable:``.

    Mutant killed: an outage answered from a fallback that skips the permission check,
    which returns hits the key may not read.
    """
    for key_name in KEY_NAMES:
        assert (await target.client(key_name).get("/v1/me")).status_code == httpx.codes.OK
    mcp_url = os.environ.get(MCP_URL_VARIABLE) if target.mode is E2eMode.STACK else None

    async with target.postgres_stopped():
        until = time.monotonic() + (target.cache_ttl + EXPIRY_SLACK).total_seconds()
        problems = _window_problems(await _window_answers(target, until))
        after: dict[str, tuple[int, int, bool]] = {}
        for key_name in KEY_NAMES:
            client = target.client(key_name)
            me = await client.get("/v1/me")
            search = await client.post("/v1/search", json=SEARCH_BODY)
            after[key_name] = (me.status_code, search.status_code, "items" in search.json())
        mcp_texts = {
            key_name: await mcp_search_text(mcp_url, target.keys[key_name])
            for key_name in (KEY_NAMES if mcp_url else ())
        }
    await _wait_until_every_key_answers(target)

    assert problems == []
    assert after == dict.fromkeys(KEY_NAMES, (503, 503, False))
    assert all(text.startswith(MCP_UNAVAILABLE_PREFIX) for text in mcp_texts.values())


async def test_every_protected_operation_fails_closed_when_postgres_is_cut(
    target: E2eTarget,
) -> None:
    """Once the cached contexts expire, every protected and admin request answers 503.

    One cut of the search login, then every matrix request of every operation as the
    tenant admin and as a reader. This proves the key check fails closed; stopping a
    stack's PostgreSQL proves the whole-database outage. In process only.

    Mutant killed: a route that answers from a cache or a fallback during an outage.
    """
    in_process_stores(target)
    columns = (Column.ADMIN, Column.ENG)

    async with target.postgres_stopped():
        for column in columns:
            await wait_for(
                _me_answers(target.column_client(column), httpx.codes.SERVICE_UNAVAILABLE),
                within=target.cache_ttl + EXPIRY_SLACK,
                what=f"{column} answering 503",
            )
        failures: list[str] = []
        for operation in sorted(OPERATIONS):
            for variant, request in MATRIX_REQUESTS[operation].items():
                for column in columns:
                    response = await target.send(column, request)
                    code = _code(response)
                    if (response.status_code, code) != (503, UNAVAILABLE) or content_tokens(
                        response.text
                    ):
                        failures.append(
                            f"{operation} ({variant}) as {column}: {response.status_code} {code}"
                        )
    await _wait_until_every_key_answers(target)

    assert failures == []


async def _searches_again(target: E2eTarget) -> None:
    """Wait until hr.user's search finds its CPM canary again."""

    async def found() -> bool:
        response = await target.client("hr.user").post(
            "/v1/search", json={"query": "CANARY-CPM", "top_k": 50}
        )
        return response.status_code == httpx.codes.OK and "CANARY-CPM" in response.text

    await wait_for(found, within=RECOVERY, what="search working again")


async def test_every_search_route_errors_when_qdrant_is_cut(target: E2eTarget) -> None:
    """With Qdrant cut, search, evidence and chat answer 503 to every key with grants.

    No answer holds ``items`` or any canary token, while who-am-I still answers 200.
    nogroup.user's search answers 200 with no hits, because a key with no grant reads no
    store at all. In process only.

    Mutant killed: a Qdrant outage answered as an empty 200, which hides it.
    """
    in_process_stores(target)

    async with target.qdrant_stopped():
        failures: list[str] = []
        for column in READERS_WITH_GRANTS:
            for operation, variant in QDRANT_CELLS:
                response = await target.send(column, MATRIX_REQUESTS[operation][variant])
                body = response.json()
                if (
                    (response.status_code, _code(response)) != (503, UNAVAILABLE)
                    or "items" in body
                    or content_tokens(response.text)
                ):
                    failures.append(f"{operation} ({variant}) as {column}: {response.status_code}")
        me = await target.client("hr.user").get("/v1/me")
        nogroup = await target.client("nogroup.user").post("/v1/search", json=SEARCH_BODY)
    await _searches_again(target)

    assert failures == []
    assert me.status_code == httpx.codes.OK
    assert (nogroup.status_code, nogroup.json()) == (200, {"items": []})


async def _fresh_key(
    target: E2eTarget, undo: AsyncExitStack, email: str, name: str
) -> httpx.AsyncClient:
    """Issue a new key to the user with ``email``, revoked when ``undo`` closes."""
    admin = target.client(CBTW)
    response = await admin.post(
        "/v1/admin/keys",
        json={
            "user_id": target.references.user_ids[email],
            "name": f"{name}-{time.monotonic_ns()}",
            "expires_in_days": 1,
        },
    )
    assert response.status_code == httpx.codes.CREATED, response.status_code
    issued = response.json()
    undo.push_async_callback(_revoke, admin, issued["key_id"])
    return target.client(None, raw_authorization=f"Bearer {issued['secret']}")


async def _revoke(admin: httpx.AsyncClient, key_id: str) -> None:
    """Revoke one key and require 204."""
    assert (await admin.delete(f"/v1/admin/keys/{key_id}")).status_code == httpx.codes.NO_CONTENT


async def test_cached_context_keeps_admin_and_chat_session_routes_answering_for_one_ttl(
    target: E2eTarget,
) -> None:
    """Within one TTL of a permission-store outage, admin and chat-session routes still answer.

    They read nothing from the permission store after the key check, so a cached context
    serves them. Fresh keys are loaded once just before the cut, so their contexts are as
    young as can be. Right after the cut the tenant admin still lists projects and the
    reader still lists its chat sessions, while search, which reads the store again,
    answers 503 at once. Within the 2-second TTL and one second both cached routes answer
    503 too. The keys are revoked once the store is back. In process only: there the
    search login alone is cut, while stopping a stack's PostgreSQL also stops the control
    database these routes read, so they answer 503 at once.

    Mutant killed: a context cache that never expires, which keeps answering past the TTL.
    """
    in_process_stores(target)
    async with AsyncExitStack() as undo:
        admin = await _fresh_key(target, undo, "acl.admin@example.com", "ttl-admin")
        reader = await _fresh_key(target, undo, "eng.user@example.com", "ttl-reader")
        undo.push_async_callback(_wait_until_every_key_answers, target)
        assert (await admin.get("/v1/admin/projects")).status_code == httpx.codes.OK
        assert (await reader.get("/v1/chat/sessions")).status_code == httpx.codes.OK

        async with target.postgres_stopped():
            projects = (await admin.get("/v1/admin/projects")).status_code
            sessions = (await reader.get("/v1/chat/sessions")).status_code
            search = (await reader.post("/v1/search", json=SEARCH_BODY)).status_code
            for client, path in ((admin, "/v1/admin/projects"), (reader, "/v1/chat/sessions")):
                await wait_for(
                    _answers(client, path, httpx.codes.SERVICE_UNAVAILABLE),
                    within=target.cache_ttl + EXPIRY_SLACK,
                    what=f"{path} answering 503",
                )

    assert (projects, sessions, search) == (200, 200, 503)
