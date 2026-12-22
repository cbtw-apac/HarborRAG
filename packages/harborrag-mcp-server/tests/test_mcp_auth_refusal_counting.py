"""MCP authentication refusals are counted once each, by reason."""

from __future__ import annotations

import httpx
import pytest
from acl_support import RECORDING_PROBE, RecordingTool, canary_access

from harborrag_core.contracts.errors import HarborAuthError, HarborNotFoundError
from harborrag_core.security import AccessContext
from harborrag_core.security.canary_corpus import TENANT_B
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.server import McpServer
from harborrag_mcp_server.server.http_auth import McpAuthRefusalCounter
from harborrag_runtime.observability.mcp_telemetry import AuthFailureReason, shared_mcp_telemetry

pytestmark = pytest.mark.unit


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[AuthFailureReason]:
    """Collect every auth refusal the MCP telemetry counts during the test."""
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
