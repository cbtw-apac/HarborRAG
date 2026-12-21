"""In api_key mode the static owner token administers only, and only when asked for.

The owner token never expires and cannot be revoked, and it administers every tenant, so it
is ignored without ``HARBORRAG_MCP_ALLOW_OWNER_TOKEN=true``. It reads no data, so no tenant
binds it: it carries the admin scope and no tenant claim, and every tool call it makes is
refused.
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

import httpx
import pytest
from acl_support import canary_access

from harborrag_mcp_server.__main__ import _http_auth
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfiguration, McpConfigurationStore
from harborrag_mcp_server.server import McpServer, create_mcp_server
from harborrag_mcp_server.server.http import RouteAccess, register_http_routes
from harborrag_mcp_server.server.http_auth import ADMIN_SCOPE
from harborrag_runtime.config.settings import RuntimeSettings

if TYPE_CHECKING:
    from pathlib import Path

    from fastmcp.server.auth import TokenVerifier

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TOKEN = "local-test-token-that-is-at-least-32-bytes"


@pytest.fixture
def api_key_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve HarborRAG keys in ``api_key`` mode, with the owner token set and accepted."""
    monkeypatch.setenv("HARBORRAG_MCP_AUTH_MODE", "api_key")
    monkeypatch.setenv("HARBORRAG_MCP_ALLOW_OWNER_TOKEN", "true")
    monkeypatch.setenv("HARBORRAG_MCP_BEARER_TOKEN", TOKEN)


def _auth() -> TokenVerifier:
    """Build the verifier the launched server builds, over the canary permission store."""
    arguments = argparse.Namespace(host="127.0.0.1", port=8010, path="/mcp", allowed_hosts=())
    return _http_auth(
        argparse.ArgumentParser(), arguments, RuntimeSettings(), canary_access().service
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("api_key_mode")
@pytest.mark.parametrize("acknowledgement", [None, "", "false", "1"])
async def test_owner_token_is_ignored_with_a_warning_unless_asked_for(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    acknowledgement: str | None,
) -> None:
    """A set token alone gives no one on the network the owner role over every tenant.

    Kills: the token accepted whenever it is set, as ``dev.sh`` always sets one; and the
    token ignored in silence, or its value logged.
    """
    if acknowledgement is None:
        monkeypatch.delenv("HARBORRAG_MCP_ALLOW_OWNER_TOKEN")
    else:
        monkeypatch.setenv("HARBORRAG_MCP_ALLOW_OWNER_TOKEN", acknowledgement)

    assert await _auth().verify_token(TOKEN) is None
    assert "HARBORRAG_MCP_ALLOW_OWNER_TOKEN=true" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("api_key_mode")
async def test_owner_token_is_accepted_beside_keys_without_a_tenant() -> None:
    """Beside the keys, the owner token is accepted as the owner, bound to no tenant.

    Kills: the owner token refused unless a tenant binds it, and a tenant claim minted
    for it.
    """
    access = await _auth().verify_token(TOKEN)

    assert access is not None
    assert access.claims["role"] == "owner"
    assert "tenants" not in access.claims
    assert ADMIN_SCOPE in access.scopes


@pytest.mark.asyncio
@pytest.mark.usefixtures("api_key_mode")
async def test_owner_token_administers_and_reads_no_data_in_api_key_mode(tmp_path: Path) -> None:
    """The owner keeps the status UI's configuration and catalog, and runs no tool.

    Kills: the owner token reading data beside the keys, and its catalog bound to a tenant.
    """
    verifier = _auth()
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    registry = McpServer(audit=audit, known_tenants=("demo",))
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            config_response = await client.get("/api/config", headers=headers)
            catalog = await client.get("/api/tools", headers=headers)
            call = await client.post(
                "/api/tools/call",
                headers=headers,
                json={"name": "vector_search", "arguments": {"query": "harbor"}},
            )

    assert config_response.status_code == 200
    assert catalog.status_code == 200
    assert catalog.json()["tenant_id"] is None
    assert catalog.json()["any_tenant"] is True
    assert catalog.json()["tenants"] == ["demo"]
    assert call.status_code == 403
    assert call.json() == {"error": "tool calls need a HarborRAG key"}
