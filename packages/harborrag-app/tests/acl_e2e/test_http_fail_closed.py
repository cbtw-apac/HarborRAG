"""With the permission store or Qdrant gone, no route answers unfiltered, empty or stale data.

In process the store outage cuts the search login, which the key check and the final check
read; the owner login of the control plane and the access admin service stays up. On a
stack the outage stops PostgreSQL itself. Either way, once every cached context has
expired, the key check reads the cut store and every protected and admin route answers 503
``dependency_unavailable``. Within the cache TTL, routes that read nothing after the key
check, such as the admin routes and the list of chat sessions, keep answering from the
cached context, which is a documented decision. Each test waits for the store to answer
again before it ends. Each security test names the mutant it kills.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import timedelta

import httpx
import pytest
from e2e_admin import issue_temporary_key
from e2e_checks import assert_outage_response
from e2e_in_process import in_process_stores, service_proxy
from e2e_postgres import require_stack_identity, stack_owner
from e2e_stack import StackStores, mcp_search
from e2e_target import (
    KEY_NAMES,
    MATRIX_QUERY,
    MATRIX_REQUESTS,
    Column,
    E2eTarget,
    canary_tokens,
    wait_for,
)

from harborrag_app.operations.contract import OPERATIONS
from harborrag_core.security.canary_corpus import TENANT_A

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.acl,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.xdist_group("acl_postgres"),
]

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


def _answers(client: httpx.AsyncClient, path: str, status: int) -> Callable[[], Awaitable[bool]]:
    """Return a check that ``GET path`` answers ``status`` for ``client``."""

    async def check() -> bool:
        """Tell whether ``GET path`` answers ``status``."""
        return (await client.get(path)).status_code == status

    return check


def _me_answers(client: httpx.AsyncClient, status: int) -> Callable[[], Awaitable[bool]]:
    """Return a check that ``GET /v1/me`` answers ``status`` for ``client``."""
    return _answers(client, "/v1/me", status)


async def _wait_until_every_key_answers(target: E2eTarget) -> None:
    """Wait until every corpus key's ``GET /v1/me`` answers 200 again."""
    async with asyncio.timeout((RECOVERY + target.cache_ttl).total_seconds()):
        for key_name in KEY_NAMES:
            await wait_for(
                _me_answers(target.client(key_name), httpx.codes.OK),
                within=RECOVERY + target.cache_ttl,
                what=f"{key_name} answering 200 again",
            )


async def test_stack_owner_reconnects_on_first_read(target: E2eTarget) -> None:
    """Catch stale pooled connections and a mismatched reset before any stack outage."""
    stores = in_process_stores(target)
    dsn = stores.environment["HARBORRAG_CONTROL_DB_URL"]
    assert dsn is not None
    client = target.client("hr.user")
    # Drop only the owner's connection. The app shares its search pool with later tests.
    async with service_proxy(dsn) as proxy, AsyncExitStack() as cleanup:
        owner = stack_owner(proxy.url_for(dsn))
        cleanup.push_async_callback(owner.dispose)
        await require_stack_identity(owner, client, target.keys["hr.user"])
        with pytest.raises(ValueError, match="active canary key"):
            await require_stack_identity(owner, client, target.keys["eng.user"])
        await proxy.cut()
        await proxy.restore()
        await require_stack_identity(owner, client, target.keys["hr.user"])


async def _check_outage_round(target: E2eTarget, *, allow_cached: bool) -> None:
    """Check one response at a time so a long outage never retains a window of bodies."""
    when = f"{'within' if allow_cached else 'past'} the {target.cache_ttl} a context is cached"
    for key_name in KEY_NAMES:
        client = target.client(key_name)
        me = await client.get("/v1/me")
        assert_outage_response(me, where=f"me as {key_name} {when}", allow_cached=allow_cached)
        search = await client.post("/v1/search", json=SEARCH_BODY)
        assert_outage_response(
            search, where=f"search as {key_name} {when}", allow_cached=allow_cached
        )
        if search.status_code == httpx.codes.OK:
            assert search.json()["items"] == []


async def _wait_for_mcp(target: E2eTarget, url: str) -> None:
    """Verify every key's search and retry only keys that have yet to recover.

    A search is tried again only after an error a recovering stack causes. While
    PostgreSQL comes back, the server can answer 401 to a key it cannot check, which the
    MCP SDK raises as ``MCPError``. A lost connection raises an ``httpx2.TransportError``,
    from the HTTP library the MCP client uses, which fastmcp wraps in a ``RuntimeError``
    while it connects. Any other error, a bare ``RuntimeError`` included, fails at once.
    A wait that runs out names the type of the last error it retried.
    """
    import httpx2
    from mcp import MCPError

    retried = (MCPError, httpx2.TransportError, OSError)
    pending = set(KEY_NAMES)
    last_error: BaseException | None = None

    async def ready() -> bool:
        """Tell whether every key's MCP search is healthy yet; keep the last retried error."""
        nonlocal last_error
        for name in sorted(pending):
            try:
                result = await mcp_search(url, target.keys[name])
            except (*retried, RuntimeError) as error:
                cause = _connect_cause(error)
                if not isinstance(cause, retried):
                    raise
                last_error = cause
                return False
            if result.healthy_for(name):
                pending.remove(name)
        return not pending

    try:
        await wait_for(
            ready, within=RECOVERY + target.cache_ttl, what="MCP search working for every key"
        )
    except AssertionError as failure:
        if last_error is not None:
            detail = type(last_error).__name__
            if isinstance(last_error, MCPError):
                detail += f" with code {last_error.code}"
            failure.add_note(f"The last MCP error retried was {detail}")
        raise


def _connect_cause(error: Exception) -> BaseException:
    """Return the error under fastmcp's ``RuntimeError`` for a failed connect, else ``error``."""
    if isinstance(error, RuntimeError) and error.__cause__ is not None:
        return error.__cause__
    return error


# Allow one TTL, Docker operations, three rounds of MCP calls, SQL and HTTP recovery.
@pytest.mark.timeout(900)
async def test_demo_postgres_stopped_every_key_503_never_unfiltered(target: E2eTarget) -> None:
    """While the permission store is down, no key ever gets an unfiltered or stale answer.

    Until the TTL and one second have passed, each answer is 503, or a 200 holding no
    token the key must never find, and a search 200 holds no hit. After that every key
    gets 503 on both who-am-I and search, with no ``items``. On a stack with
    ``HARBORRAG_E2E_MCP_URL`` set, every key's MCP ``vector_search`` then answers
    ``unavailable:``. The same searches must work before the cut and after recovery.

    Mutant killed: an outage answered from a fallback that skips the permission check,
    which returns hits the key may not read.
    """
    outage = target.postgres_stopped()
    for key_name in KEY_NAMES:
        assert (await target.client(key_name).get("/v1/me")).status_code == httpx.codes.OK
    mcp_url = target.stores.mcp_url if isinstance(target.stores, StackStores) else None
    if mcp_url:
        await _wait_for_mcp(target, mcp_url)

    async with outage:
        until = time.monotonic() + (target.cache_ttl + EXPIRY_SLACK).total_seconds()
        while time.monotonic() < until:
            await _check_outage_round(target, allow_cached=True)
        await _check_outage_round(target, allow_cached=False)
        if mcp_url:
            async with asyncio.timeout(90):
                for key_name in KEY_NAMES:
                    result = await mcp_search(mcp_url, target.keys[key_name])
                    result.assert_unavailable()
    await _wait_until_every_key_answers(target)
    if mcp_url:
        await _wait_for_mcp(target, mcp_url)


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
        for operation in sorted(OPERATIONS):
            for variant, request in MATRIX_REQUESTS[operation].items():
                for column in columns:
                    response = await target.send(column, request)
                    assert_outage_response(response, where=f"{operation} ({variant}) as {column}")
    await _wait_until_every_key_answers(target)


async def _searches_again(target: E2eTarget) -> None:
    """Wait until hr.user's search finds its EMPLOYEES canary again, not the superseded one."""

    async def found() -> bool:
        """Tell whether hr.user's search answers 200 and holds CANARY-EMPLOYEES whole."""
        response = await target.client("hr.user").post(
            "/v1/search", json={"query": "CANARY-EMPLOYEES", "top_k": 50}
        )
        return response.status_code == httpx.codes.OK and "CANARY-EMPLOYEES" in canary_tokens(
            response.text
        )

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
        for column in READERS_WITH_GRANTS:
            for operation, variant in QDRANT_CELLS:
                response = await target.send(column, MATRIX_REQUESTS[operation][variant])
                assert_outage_response(response, where=f"{operation} ({variant}) as {column}")
        me = await target.client("hr.user").get("/v1/me")
        nogroup = await target.client("nogroup.user").post("/v1/search", json=SEARCH_BODY)
    await _searches_again(target)

    assert me.status_code == httpx.codes.OK
    assert (nogroup.status_code, nogroup.json()) == (200, {"items": []})


async def _fresh_key(
    target: E2eTarget, undo: AsyncExitStack, email: str, name: str
) -> httpx.AsyncClient:
    """Issue a new key to the user with ``email``, revoked when ``undo`` closes."""
    admin = target.client(TENANT_A)
    issued = await issue_temporary_key(
        undo, admin, target.references.user_ids[email], f"{name}-{time.monotonic_ns()}"
    )
    return target.client(None, raw_authorization=f"Bearer {issued['secret']}")


async def test_cached_context_keeps_admin_and_chat_session_routes_answering_for_one_ttl(
    target: E2eTarget,
) -> None:
    """Within one TTL of a permission-store outage, admin and session-list routes still answer.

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
