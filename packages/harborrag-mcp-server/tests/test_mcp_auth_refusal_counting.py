"""MCP authentication refusals are counted once each, by reason."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from acl_support import KEY_ENVIRONMENT, RECORDING_PROBE, RecordingTool, canary_access
from starlette.applications import Starlette
from starlette.middleware import Middleware

import harborrag_mcp_server
import harborrag_mcp_server.__main__ as cli
import harborrag_runtime.composition.readers as readers
from harborrag_core.contracts.errors import HarborAuthError, HarborNotFoundError
from harborrag_core.security import AccessContext
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import TENANT_B
from harborrag_engine.security import AccessService
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.server import McpServer, create_mcp_server
from harborrag_mcp_server.server.http_auth import McpAuthRefusalCounter
from harborrag_mcp_server.server.request_limits import request_limits_from_environment
from harborrag_runtime.observability.mcp_telemetry import AuthFailureReason, shared_mcp_telemetry

pytestmark = pytest.mark.unit

_PACKAGED_CONFIG = Path(harborrag_mcp_server.__file__).parent / "defaults" / "mcp.yaml"
_STORE_SECRET = "hunter2-canary"
"""A password the error of a broken key check carries; no log or answer may repeat it."""


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[AuthFailureReason]:
    """Collect every auth refusal the MCP telemetry counts during the test."""
    counted: list[AuthFailureReason] = []
    monkeypatch.setattr(shared_mcp_telemetry(), "record_auth_failure", counted.append)
    return counted


def _launched_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, access: AccessService
) -> Starlette:
    """Return the HTTP app the launcher builds and serves, over ``access`` and no backend."""
    runtime = SimpleNamespace(
        access=access,
        invoker=None,
        references=KnowledgeReferenceStore(),
        config_provider=None,
        tenant_directory=None,
    )
    monkeypatch.setattr(readers, "open_reader_application", lambda settings: runtime)
    monkeypatch.setenv("HARBORRAG_ENV", "dev")
    monkeypatch.setenv("HARBORRAG_MCP_AUTH_MODE", "api_key")
    monkeypatch.delenv("HARBORRAG_MCP_BEARER_TOKEN", raising=False)
    arguments = argparse.Namespace(
        transport="http",
        host="127.0.0.1",
        port=8010,
        path="/mcp",
        allowed_hosts=(),
        config=str(_PACKAGED_CONFIG),
        audit_path=tmp_path / "audit.jsonl",
        request_limits=request_limits_from_environment({}),
    )
    server = cli._compose_server(argparse.ArgumentParser(), arguments, create_mcp_server)
    assert server.auth is not None
    cli._register_routes(
        server.transport, arguments, server.registry, server.configuration, server.auth, ui=False
    )
    return server.transport.http_app(
        path="/mcp", middleware=[Middleware(McpAuthRefusalCounter, path="/mcp")]
    )


async def _status(app: Starlette, path: str, key: str) -> int:
    """Send one request with ``key`` as its bearer and return the answer's status."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8010"
    ) as client:
        response = await client.get(path, headers={"Authorization": f"Bearer {key}"})
    assert _STORE_SECRET not in response.text
    return response.status_code


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/api/tools"])
async def test_a_rejected_key_is_counted_once_on_every_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    refusals: list[AuthFailureReason],
    path: str,
) -> None:
    """The launched server counts a rejected key once, on ``/mcp`` and on a side route.

    Kills: the counting verifier wired to the side routes as well as to the transport, whose
    middleware has already checked and counted the bearer of every request.
    """
    app = _launched_app(monkeypatch, tmp_path, canary_access().service)

    assert await _status(app, path, generate_key(KEY_ENVIRONMENT).raw_key) == 401
    assert refusals == [AuthFailureReason.REJECTED_BEARER]


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/api/tools"])
async def test_a_key_check_that_breaks_is_refused_and_counted_as_a_verifier_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    refusals: list[AuthFailureReason],
    path: str,
) -> None:
    """A valid key whose check raises gets the usual 401, counted once as a verifier error.

    Kills: a broken check counted as a rejected key, which blames the caller for a server
    fault; one that opens a session or answers 500; and its message, which can hold a
    database password, written to a log.
    """
    access = canary_access()

    async def broken(raw_key: str) -> None:
        del raw_key
        raise RuntimeError(f"postgresql://reader:{_STORE_SECRET}@db.internal/x")

    monkeypatch.setattr(access.service, "context_for_key", broken)
    app = _launched_app(monkeypatch, tmp_path, access.service)

    with caplog.at_level("DEBUG"):
        status = await _status(app, path, access.keys["hr.user"])

    assert status == 401
    assert refusals == [AuthFailureReason.VERIFIER_ERROR]
    assert "RuntimeError" in caplog.text
    assert _STORE_SECRET not in caplog.text


async def _always_unauthorized(scope, receive, send) -> None:
    """Answer every request with 401, as FastMCP does for a request without a token."""
    del scope, receive
    await send({"type": "http.response.start", "status": 401, "headers": []})
    await send({"type": "http.response.body", "body": b""})


@pytest.mark.asyncio
async def test_a_tokenless_request_to_the_mcp_endpoint_is_counted_once(
    refusals: list[AuthFailureReason],
) -> None:
    """Only a tokenless request to the MCP endpoint counts as a missing token, once."""
    app = McpAuthRefusalCounter(_always_unauthorized, path="/mcp")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mcp.test"
    ) as client:
        await client.post("/mcp")
        await client.post("/mcp/", headers={"Authorization": "Basic abc"})
        await client.post("/mcp", headers={"Authorization": "Bearer rejected-key"})
        await client.get("/api/config")

    assert refusals == [AuthFailureReason.MISSING_BEARER, AuthFailureReason.MISSING_BEARER]


@pytest.mark.asyncio
async def test_a_tool_call_refused_for_its_role_or_tenant_is_counted(
    monkeypatch: pytest.MonkeyPatch, refusals: list[AuthFailureReason]
) -> None:
    """A not-found refusal counts as a tenant refusal, and a forbidden one as a role refusal.

    Kills: refusals that stop being counted once the registry, not the token claims,
    decides them.
    """
    access = canary_access()
    registry = McpServer(tools=[RecordingTool()], audit=McpAuditLog(), access=access.service)
    hr = await access.service.context_for_key(access.keys["hr.user"])

    with pytest.raises(HarborNotFoundError):
        await registry.call_tool(RECORDING_PROBE, {"tenant_id": TENANT_B}, caller=hr)
    await registry.call_tool(RECORDING_PROBE, {}, caller=hr)

    async def forbidden(caller: object, request: object) -> AccessContext:
        raise HarborAuthError("forbidden", forbidden=True)

    monkeypatch.setattr(access.service, "check_request", forbidden)
    with pytest.raises(HarborAuthError):
        await registry.call_tool(RECORDING_PROBE, {}, caller=hr)

    assert refusals == [AuthFailureReason.TENANT_DENIED, AuthFailureReason.ROLE_DENIED]


class _UnwritableAudit(McpAuditLog):
    """An audit trail that cannot be written."""

    def start(self, *_: object, **__: object) -> str:
        """Fail to record the attempt."""
        raise OSError


@pytest.mark.asyncio
async def test_a_refused_tenant_is_counted_when_its_audit_cannot_be_written(
    refusals: list[AuthFailureReason],
) -> None:
    """A tenant outside the grants is counted even though the audit failure propagates.

    Kills: the refusal audited before it is counted, so a full disk hides a caller probing
    other tenants.
    """
    access = canary_access()
    registry = McpServer(tools=[RecordingTool()], audit=_UnwritableAudit(), access=access.service)
    hr = await access.service.context_for_key(access.keys["hr.user"])

    with pytest.raises(OSError):
        await registry.call_tool(RECORDING_PROBE, {"tenant_id": TENANT_B}, caller=hr)

    assert refusals == [AuthFailureReason.TENANT_DENIED]
