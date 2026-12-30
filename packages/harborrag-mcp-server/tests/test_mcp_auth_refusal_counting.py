from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from harborrag_mcp_server.server import _request_principal_id
from harborrag_mcp_server.server.http_auth import McpAuthRefusalCounter
from harborrag_runtime.observability.mcp_telemetry import AuthFailureReason, shared_mcp_telemetry

pytestmark = pytest.mark.unit


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[AuthFailureReason]:
    counted: list[AuthFailureReason] = []
    monkeypatch.setattr(shared_mcp_telemetry(), "record_auth_failure", counted.append)
    return counted


async def _always_unauthorized(scope, receive, send) -> None:
    """Answer every request with 401, as FastMCP does for a request without a token."""
    del scope, receive
    await send({"type": "http.response.start", "status": 401, "headers": []})
    await send({"type": "http.response.body", "body": b""})


@pytest.mark.asyncio
async def test_a_tokenless_request_to_the_mcp_endpoint_is_counted_once(
    refusals: list[AuthFailureReason],
) -> None:
    app = McpAuthRefusalCounter(_always_unauthorized, path="/mcp")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mcp.test"
    ) as client:
        await client.post("/mcp")
        await client.post("/mcp/", headers={"Authorization": "Basic abc"})
        await client.post("/mcp", headers={"Authorization": "Bearer rejected-key"})
        await client.get("/api/config")

    assert refusals == [AuthFailureReason.MISSING_BEARER, AuthFailureReason.MISSING_BEARER]


def test_a_tool_call_refused_for_its_role_or_tenant_is_counted(
    monkeypatch: pytest.MonkeyPatch, refusals: list[AuthFailureReason]
) -> None:
    dependencies = pytest.importorskip("fastmcp.server.dependencies")
    guest = SimpleNamespace(claims={"sub": "guest-1", "role": "guest"}, client_id="client")
    monkeypatch.setattr(dependencies, "get_access_token", lambda: guest)
    with pytest.raises(PermissionError):
        _request_principal_id("demo")
    reader = SimpleNamespace(
        claims={"sub": "reader-1", "role": "reader", "tenants": ["demo"]}, client_id="client"
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: reader)
    with pytest.raises(PermissionError):
        _request_principal_id("other")
    assert _request_principal_id("demo") == "reader-1"

    assert refusals == [AuthFailureReason.ROLE_DENIED, AuthFailureReason.TENANT_DENIED]
