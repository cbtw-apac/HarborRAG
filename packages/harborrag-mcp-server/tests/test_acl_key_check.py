"""MCP key check: the verifier resolves each HarborRAG key to its caller, one 401 for the rest.

The identity and rejection tests run over the real streamable-HTTP transport, because the
in-memory MCP client skips bearer authentication.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx
import pytest
from acl_support import (
    BASE_URL,
    CANONICAL_BODY,
    CANONICAL_CHALLENGE,
    MCP_PATH,
    canary_access,
    raw_initialize,
    same_key_other_secret,
    verified_app,
)
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import SecretStr
from starlette.requests import Request

from harborrag_core.contracts.access import CallerSummary
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    KeyChecksBusyError,
)
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.schemas.ids import TenantId, new_grant_id
from harborrag_core.security.grants import CallerAccess, Grant, GrantRole, ResourceRef
from harborrag_mcp_server.server import McpServer, create_mcp_server
from harborrag_mcp_server.server.api_keys import create_access_key_verifier
from harborrag_mcp_server.server.callers import (
    KeyAccessToken,
    caller_of_token,
    key_caller,
    request_caller,
)
from harborrag_mcp_server.server.http import create_local_token_verifier
from harborrag_mcp_server.server.http_auth import READER_ROLES, authenticated_principal
from harborrag_runtime.observability.mcp_telemetry import AuthFailureReason, shared_mcp_telemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl]

OWNER_TOKEN = "owner-token-for-tests-at-least-32-bytes-long"
UNKNOWN_KEY = f"hrk_dev_v1_{'ab' * 12}.{'x' * 43}"
PAST_CACHE_TTL = 61


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[AuthFailureReason]:
    """Collect every auth refusal the MCP telemetry counts during the test."""
    counted: list[AuthFailureReason] = []
    monkeypatch.setattr(shared_mcp_telemetry(), "record_auth_failure", counted.append)
    return counted


def _bearer(key: str) -> str:
    return f"Bearer {key}"


@pytest.mark.asyncio
async def test_verifier_resolves_the_key_to_its_caller() -> None:
    """The token carries the caller ``context_for_key`` resolves, keyed by its key ID.

    Kills: identity rebuilt from claims.
    """
    access = canary_access()
    verifier = create_access_key_verifier(access.service)

    token = await verifier.verify_token(access.keys["hr.user"])

    assert caller_of_token(token) == await access.service.context_for_key(access.keys["hr.user"])
    assert token is not None
    assert token.client_id == f"key:{access.store.key_id('hr.user')}"


@pytest.mark.asyncio
async def test_missing_invalid_expired_and_revoked_keys_get_identical_401() -> None:
    """Every bearer that is not a usable key gets one and the same 401.

    That covers no key, a bearer that is not a key, an unknown key, a known key ID with
    a wrong secret, and a revoked and an expired key.

    Kills: no normalization (missing differs from invalid), a different answer for
    revoked keys, and a wrong secret or a malformed bearer answered unlike an unknown key,
    which tells a caller that a key ID exists or that a bearer was not even parsed.
    """
    access = canary_access()
    access.store.revoke_key("eng.user", at=access.clock.wall())
    access.store.set_key_expiry("tenantb.user", access.clock.wall() - timedelta(seconds=1))
    app = verified_app(access)

    async with app.router.lifespan_context(app):
        responses = [
            await raw_initialize(app, None),
            await raw_initialize(app, "Bearer not-a-key"),
            await raw_initialize(app, _bearer(UNKNOWN_KEY)),
            await raw_initialize(app, _bearer(same_key_other_secret(access.keys["hr.user"]))),
            await raw_initialize(app, _bearer(access.keys["eng.user"])),
            await raw_initialize(app, _bearer(access.keys["tenantb.user"])),
        ]

    assert [response.status_code for response in responses] == [401] * 6
    assert {response.headers["www-authenticate"] for response in responses} == {CANONICAL_CHALLENGE}
    assert {response.headers["content-type"] for response in responses} == {"application/json"}
    assert {response.content for response in responses} == {responses[0].content}
    assert responses[0].json() == CANONICAL_BODY


@pytest.mark.asyncio
async def test_revoked_key_stops_within_60_seconds() -> None:
    """A revoked key keeps its cached caller for under a minute, then gets 401.

    Kills: no cache expiry, and a verifier that keeps accepted keys for good.
    """
    access = canary_access()
    app = verified_app(access)
    key = _bearer(access.keys["hr.user"])

    async with app.router.lifespan_context(app):
        before = await raw_initialize(app, key)
        access.store.revoke_key("hr.user", at=access.clock.wall())
        access.clock.advance(59)
        cached = await raw_initialize(app, key)
        access.clock.advance(2)
        after = await raw_initialize(app, key)

    assert [before.status_code, cached.status_code, after.status_code] == [200, 200, 401]


@pytest.mark.asyncio
async def test_store_outage_lets_the_session_open_but_marks_the_caller_unavailable() -> None:
    """During an outage a well-formed key opens the session, and its caller is unavailable.

    Kills: today's ``None`` on outage, which answers 401.
    """
    access = canary_access()
    access.store.fail = True
    app = verified_app(access)
    key = access.keys["eng.user"]

    async with app.router.lifespan_context(app):
        response = await raw_initialize(app, _bearer(key))
    token = await create_access_key_verifier(access.service).verify_token(key)

    assert response.status_code == 200
    with pytest.raises(HarborAuthorizationUnavailableError):
        caller_of_token(token)
    assert token is not None
    assert token.client_id == f"key:{access.store.key_id('eng.user')}"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["mcp", "side_route"])
@pytest.mark.parametrize("checks_before", [0, 1])
async def test_a_key_shed_under_load_is_told_to_retry_and_opens_no_session(
    route: str,
    checks_before: int,
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[AuthFailureReason],
) -> None:
    """A key that could not be checked gets 503 with ``Retry-After``, on every route.

    A side route checks its bearer once more than ``/mcp``, so one shed check is enough to
    stop it. No session opens, and the key is not counted as refused.

    Kills: a key check dropped under load answered 401 ``invalid_token``, which tells a
    client to drop a valid key; and one answered like an outage, which lets a flood of
    invented keys open sessions until real callers get none.
    """
    access = canary_access()
    app = verified_app(access)
    key = access.keys["hr.user"]
    resolved = await access.service.context_for_key(key)
    checks = iter([resolved] * (checks_before if route == "side_route" else 0))

    async def shed(raw_key: str) -> CallerAccess:
        del raw_key
        for caller in checks:
            return caller
        raise KeyChecksBusyError("too many key checks are waiting")

    monkeypatch.setattr(access.service, "context_for_key", shed)

    async with app.router.lifespan_context(app):
        if route == "mcp":
            response = await raw_initialize(app, _bearer(key))
        else:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                response = await client.get("/api/tools", headers={"Authorization": _bearer(key)})

    assert response.status_code == 503
    assert response.json() == {"error": "unavailable: permissions could not be read; retry later"}
    assert response.headers["retry-after"] == "1"
    assert "mcp-session-id" not in response.headers
    assert refusals == []


@pytest.mark.asyncio
async def test_malformed_key_is_rejected_without_a_store_lookup_during_an_outage() -> None:
    """A bearer that is not a key never reaches the store, so an outage cannot open a session.

    Kills: a store lookup for any bearer, which would let an outage turn garbage into
    sessions.
    """
    access = canary_access()
    access.store.fail = True
    app = verified_app(access)

    async with app.router.lifespan_context(app):
        response = await raw_initialize(app, "Bearer not-a-key")

    assert response.status_code == 401
    assert access.store.calls["load_key"] == 0


@pytest.mark.asyncio
async def test_presented_key_is_never_kept_on_the_token_or_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Accepted, rejected and unavailable keys stay out of the token and every log line.

    Kills: storing or logging the bearer (SEC-6).
    """
    caplog.set_level(logging.DEBUG)
    access = canary_access()
    access.store.revoke_key("eng.user", at=access.clock.wall())
    verifier = create_access_key_verifier(access.service)
    accepted, rejected = access.keys["hr.user"], access.keys["eng.user"]
    unavailable = access.keys["workflow.service"]
    app = verified_app(access)

    accepted_token = await verifier.verify_token(accepted)
    assert await verifier.verify_token(rejected) is None
    async with app.router.lifespan_context(app):
        await raw_initialize(app, _bearer(accepted))
        await raw_initialize(app, _bearer(rejected))
        access.store.fail = True
        await raw_initialize(app, _bearer(unavailable))
    unavailable_token = await verifier.verify_token(unavailable)

    for raw, token in ((accepted, accepted_token), (unavailable, unavailable_token)):
        assert isinstance(token, KeyAccessToken)
        assert token.token == ""
        assert raw not in repr(token)
        assert raw not in token.model_dump_json()
    for raw in (accepted, rejected, unavailable):
        assert raw not in caplog.text


@pytest.mark.asyncio
async def test_owner_and_none_tokens_are_not_callers() -> None:
    """Neither no token nor the static owner token is a data caller; both are unauthenticated.

    Kills: the owner token being given a caller.
    """
    owner = await create_local_token_verifier(OWNER_TOKEN).verify_token(OWNER_TOKEN)
    assert owner is not None

    for token in (None, owner):
        with pytest.raises(HarborAuthError) as refused:
            caller_of_token(token)
        assert refused.value.forbidden is False


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["", "   "])
async def test_a_key_token_needs_a_session_binding(binding: str) -> None:
    """Neither key token factory makes a token whose session binding is blank.

    Kills: a blank binding accepted, which binds the key's sessions on its key ID alone, so
    anyone who knows a key ID and a session ID could join that session during an outage.
    """
    access = canary_access()
    caller = await access.service.context_for_key(access.keys["hr.user"])

    with pytest.raises(HarborInvariantError):
        KeyAccessToken.for_caller(caller, session_binding=binding)
    with pytest.raises(HarborInvariantError):
        KeyAccessToken.permissions_unavailable(caller.key_id, session_binding=binding)


@pytest.mark.asyncio
async def test_side_routes_answer_missing_and_rejected_keys_identically() -> None:
    """``GET /api/tools`` answers no key and a bad key with the same status, header and JSON.

    Kills: distinct "missing" and "invalid" messages, and a ``WWW-Authenticate`` challenge
    sent for only one of them, either of which lets a caller tell probing apart.
    """
    access = canary_access()
    app = verified_app(access)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            missing = await client.get("/api/tools")
            rejected = await client.get("/api/tools", headers={"Authorization": "Bearer nope"})

    assert missing.status_code == rejected.status_code == 401
    assert missing.json() == rejected.json() == {"error": "invalid API key"}
    assert missing.headers["www-authenticate"] == rejected.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_counting_verifier_counts_each_rejected_key_once(
    refusals: list[AuthFailureReason],
) -> None:
    """One bad key counts one rejected bearer, and a permission outage counts none.

    Kills: an outage counted as rejected keys, which would page for an attack that is a
    database outage.
    """
    access = canary_access()
    app = verified_app(access)

    async with app.router.lifespan_context(app):
        rejected = await raw_initialize(app, _bearer(UNKNOWN_KEY))
        counted_for_rejected = list(refusals)
        access.store.fail = True
        unavailable = await raw_initialize(app, _bearer(access.keys["hr.user"]))

    assert rejected.status_code == 401
    assert counted_for_rejected == [AuthFailureReason.REJECTED_BEARER]
    assert unavailable.status_code == 200
    assert refusals == [AuthFailureReason.REJECTED_BEARER]


@pytest.mark.asyncio
async def test_side_route_keeps_the_verified_token_on_the_request() -> None:
    """A side route's request keeps the verified key token, whose caller the route can read.

    Kills: a side route that drops the token and cannot resolve its caller.
    """
    access = canary_access()
    key = access.keys["hr.user"]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/tools",
            "headers": [(b"authorization", _bearer(key).encode())],
        }
    )

    await authenticated_principal(
        request, create_access_key_verifier(access.service), roles=READER_ROLES
    )

    assert caller_of_token(request.state.access_token) == await access.service.context_for_key(key)


@pytest.mark.asyncio
async def test_moved_key_resolves_on_mcp_as_its_old_owner() -> None:
    """A key migration 0055 moved reaches an MCP tool as its old owner, over streamable HTTP.

    The probe tool reads the caller with ``request_caller``, so the caller survives the
    transport unchanged.

    Kills: ``legacy_owner`` dropped between the key check and the tool, and a caller
    that does not reach the tool through the request.
    """
    access = canary_access()
    access.store.set_legacy_owner("workflow.service", "user-alex")
    server = create_mcp_server(
        registry=McpServer(), auth=create_access_key_verifier(access.service)
    )
    assert isinstance(server, FastMCP)

    async def caller_probe() -> dict[str, object]:
        return CallerSummary.from_access(await request_caller()).model_dump(mode="json")

    server.tool(caller_probe, name="caller_probe")
    app = server.http_app(path=MCP_PATH)

    def asgi_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **_: object,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    transport = StreamableHttpTransport(
        f"{BASE_URL}{MCP_PATH}",
        headers={"Authorization": _bearer(access.keys["workflow.service"])},
        httpx_client_factory=asgi_client,
    )
    async with app.router.lifespan_context(app):
        async with Client(transport) as client:
            result = await client.call_tool("caller_probe", {})

    assert result.structured_content is not None
    assert result.structured_content["legacy_owner"] == "user-alex"
    assert result.structured_content["principal_id"] == (
        f"group:{access.store.group_id('Workflow-Service')}"
    )


@pytest.mark.asyncio
async def test_caller_reflects_grants_added_after_the_key_was_issued() -> None:
    """A key issued before its group gained a grant carries that grant once the cache expires.

    Kills: grants frozen at issue time, or a verifier that keeps a caller beyond the cache.
    """
    access = canary_access()
    verifier = create_access_key_verifier(access.service)
    key = access.keys["hr.user"]
    all_tenants = Grant(
        new_grant_id(),
        access.store.group_id("HR"),
        ResourceRef(TenantId("CANARY-TENANT-A"), all_tenants=True),
        GrantRole.READER,
    )

    before = caller_of_token(await verifier.verify_token(key))
    access.store.seed_grant(all_tenants)
    access.clock.advance(PAST_CACHE_TTL)
    after = caller_of_token(await verifier.verify_token(key))

    assert all_tenants not in before.grants
    assert all_tenants in after.grants


@pytest.mark.asyncio
async def test_key_caller_resolves_the_configured_key_on_every_call() -> None:
    """The stdio caller source resolves its key each time, so a revocation applies.

    Kills: a source that resolves the key once and keeps the caller.
    """
    access = canary_access()
    raw = access.keys["eng.user"]
    source = key_caller(access.service, SecretStr(raw))

    expected = await access.service.context_for_key(raw)
    resolved = await source()
    access.store.revoke_key("eng.user", at=access.clock.wall())
    access.clock.advance(PAST_CACHE_TTL)

    assert resolved == expected
    with pytest.raises(HarborAuthError):
        await source()
