"""The MCP HTTP routes: status page, health, configuration API and tool playground."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import httpx
import pytest
from acl_support import (
    READER_KEY,
    CanaryAccess,
    CountingTenantDirectory,
    canary_access,
    served_app,
    tenant_reader,
)
from catalog_support import EXPECTED_READER_TOOLS
from fastmcp.server.auth import TokenVerifier

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_engine.tools.base import BaseTool, ToolSpec
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfiguration, McpConfigurationStore
from harborrag_mcp_server.server import McpServer, create_mcp_server
from harborrag_mcp_server.server import http as http_module
from harborrag_mcp_server.server.api_keys import (
    create_access_key_verifier,
    create_composite_verifier,
)
from harborrag_mcp_server.server.http import (
    RouteAccess,
    create_local_token_verifier,
    register_http_routes,
    validate_local_http_settings,
)
from harborrag_mcp_server.server.http_auth import ADMIN_SCOPE

pytestmark = pytest.mark.unit

TOKEN = "local-test-token-that-is-at-least-32-bytes"

_STATUS_PAGE = Path(http_module.__file__).parent / "static" / "status.html"


def test_status_page_markup_has_every_element_its_script_selects() -> None:
    """Every element the status page script selects exists in its markup."""
    markup, _, script = _STATUS_PAGE.read_text(encoding="utf-8").partition("<script")

    selected = set(re.findall(r"querySelector\('#([\w-]+)'\)", script))

    assert len(selected) >= 10
    assert [name for name in sorted(selected) if f'id="{name}"' not in markup] == []


@pytest.mark.parametrize("placeholder", ["__MCP_ENDPOINT__", "__MCP_TOOLS__", "__MCP_NONCE__"])
def test_status_page_keeps_each_server_filled_placeholder(placeholder: str) -> None:
    """Each placeholder the server fills appears once in the status page."""
    assert _STATUS_PAGE.read_text(encoding="utf-8").count(placeholder) == 1


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"host": "0.0.0.0"}, "may bind only"),
        ({"port": 0}, "port must be between"),
        ({"path": "mcp"}, "path must start"),
        ({"path": "/mcp/"}, "must not end"),
        ({"bearer_token": "short"}, "at least 32"),
    ],
)
def test_local_http_settings_fail_closed(overrides, message) -> None:
    """Each unsafe local HTTP setting is refused with a message naming it."""
    settings = {
        "host": "127.0.0.1",
        "port": 8010,
        "path": "/mcp",
        "bearer_token": TOKEN,
    }
    settings.update(overrides)

    with pytest.raises(ValueError, match=message):
        validate_local_http_settings(**settings)


def test_local_http_settings_accept_loopback() -> None:
    """A loopback bind is accepted and the bearer token is returned stripped."""
    assert (
        validate_local_http_settings(
            host="127.0.0.1",
            port=8010,
            path="/mcp",
            bearer_token=f"  {TOKEN}  ",
        )
        == TOKEN
    )


@pytest.mark.acl
@pytest.mark.asyncio
async def test_local_token_verifier_accepts_only_configured_token() -> None:
    """The local verifier accepts only its own token, as the owner with no tenant claim.

    Kills: a tenant claim minted for the owner token.
    """
    verifier = create_local_token_verifier(TOKEN)

    access = await verifier.verify_token(TOKEN)

    assert access is not None
    assert access.client_id == "harborrag-local"
    assert access.claims["sub"] == "harborrag-local"
    assert access.claims["role"] == "owner"
    assert "tenants" not in access.claims
    assert ADMIN_SCOPE in access.scopes
    assert await verifier.verify_token("wrong-token") is None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_http_routes_expose_ui_health_and_authenticated_mcp(tmp_path) -> None:
    """The page and health answer openly; MCP and the owner APIs need the token.

    The playground runs a call for a HarborRAG key's caller and refuses the owner token.

    Kills: the owner's playground refusal left out of the audit trail.
    """
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    canary = canary_access()
    registry = McpServer(audit=audit, access=canary.service)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = _with_keys(create_local_token_verifier(TOKEN), canary)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            page = await client.get("/")
            health = await client.get("/healthz")
            unauthenticated = await client.post(
                "/mcp",
                headers=_mcp_headers(),
                json=_initialize_request(),
            )
            authenticated = await client.post(
                "/mcp",
                headers=_mcp_headers(TOKEN),
                json=_initialize_request(),
            )
            config_without_token = await client.get("/api/config")
            config_response = await client.get(
                "/api/config",
                headers=_owner_headers(),
            )
            tools_without_token = await client.get("/api/tools")
            tools_response = await client.get("/api/tools", headers=_owner_headers())
            call_response = await client.post(
                "/api/tools/call",
                headers={"Authorization": f"Bearer {canary.keys['hr.user']}"},
                json={"name": "vector_search", "arguments": {"query": "harbor"}},
            )
            owner_call = await client.post(
                "/api/tools/call",
                headers=_owner_headers(),
                json={"name": "vector_search", "arguments": {"query": "harbor"}},
            )
            oversized_call = await client.post(
                "/api/tools/call",
                headers=_owner_headers(),
                content=b" " * (128 * 1024 + 1),
            )

    assert page.status_code == 200
    assert "HarborRAG MCP" in page.text
    assert "Tool Playground" in page.text
    assert "/api/tools/call" in page.text
    assert TOKEN not in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    assert health.status_code == 200
    assert health.json() == {
        "status": "ok",
        "service": "harborrag-mcp",
        "transport": "streamable-http",
        "mcp_path": "/mcp",
        "authentication": "bearer",
        "tool_count": len(EXPECTED_READER_TOOLS),
    }
    assert unauthenticated.status_code == 401
    assert authenticated.status_code == 200
    assert authenticated.headers["mcp-session-id"]
    assert '"protocolVersion":"2025-06-18"' in authenticated.text
    assert config_without_token.status_code == 401
    assert config_response.status_code == 200
    assert config_response.json()["configuration"]["version"] == 1
    assert TOKEN not in config_response.text
    assert tools_without_token.status_code == 401
    assert tools_response.status_code == 200
    assert [tool["name"] for tool in tools_response.json()["tools"]] == EXPECTED_READER_TOOLS
    assert call_response.status_code == 200
    assert call_response.json()["name"] == "vector_search"
    assert call_response.json()["result"] == {
        "ok": False,
        "error": "vector retrieval backend is not configured",
        "error_code": "not_configured",
    }
    hr_user = f"user:{canary.store.user_id('hr.user')}"
    assert [entry["principal_id"] for entry in audit.entries] == [hr_user] * 2 + [
        "unauthenticated"
    ] * 2
    assert owner_call.status_code == 403
    assert owner_call.json() == {"error": "tool calls need a HarborRAG key"}
    assert oversized_call.status_code == 422
    assert oversized_call.json()["error"] == "request body budget exceeded"


@pytest.mark.asyncio
async def test_owner_configuration_api_persists_and_audits_updates(tmp_path) -> None:
    """An owner's configuration update is saved, audited and refused when stale."""
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    registry = McpServer(audit=audit)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = create_local_token_verifier(TOKEN)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            current = (await client.get("/api/config", headers=_owner_headers())).json()
            updated = current["configuration"]
            updated["tools"] = {
                "vector_search": {
                    "enabled": True,
                    "defaults": {"top_k": 3},
                    "limits": {"top_k": 7},
                }
            }
            saved = await client.put(
                "/api/config",
                headers=_owner_headers(),
                json={
                    "configuration": updated,
                    "expected_revision": current["revision"],
                },
            )
            stale = await client.put(
                "/api/config",
                headers=_owner_headers(),
                json={
                    "configuration": updated,
                    "expected_revision": current["revision"],
                },
            )

    assert saved.status_code == 200
    assert saved.json()["configuration"]["tools"]["vector_search"]["defaults"] == {"top_k": 3}
    assert saved.json()["restart_required"] is True
    assert stale.status_code == 409
    assert configuration.path.is_file()
    assert "top_k: 3" in configuration.path.read_text(encoding="utf-8")
    assert audit.entries[-1]["event"] == "configuration_changed"
    assert audit.entries[-1]["principal_id"] == "harborrag-local"


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.geteuid() == 0, reason="root can write into a directory without write permission"
)
async def test_configuration_api_answers_409_when_the_file_is_read_only(tmp_path) -> None:
    """A read-only configuration file answers 409 and audits nothing."""
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    registry = McpServer(audit=audit)
    configuration = McpConfigurationStore(
        path=mounted / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = create_local_token_verifier(TOKEN)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")
    mounted.chmod(0o555)

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                current = (await client.get("/api/config", headers=_owner_headers())).json()
                saved = await client.put(
                    "/api/config",
                    headers=_owner_headers(),
                    json={
                        "configuration": current["configuration"],
                        "expected_revision": current["revision"],
                    },
                )
    finally:
        mounted.chmod(0o755)

    assert current["writable"] is False
    assert saved.status_code == 409
    assert "read-only" in saved.json()["error"]
    assert audit.entries == []


@pytest.mark.asyncio
async def test_tool_playground_offers_the_tenants_the_server_was_started_with(tmp_path) -> None:
    """The owner's catalog offers known, overridden and directory tenants, read once."""
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    registry = McpServer(
        audit=audit,
        known_tenants=("DEFAULT",),
        tenant_directory=CountingTenantDirectory(["DEFAULT", "tenant-1"]),
    )
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration.model_validate(
            {"tenants": {"override": {"tools": {"vector_search": {"enabled": False}}}}}
        ),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = create_local_token_verifier(TOKEN)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            catalog = await client.get("/api/tools", headers=_owner_headers())
            lookups_on_connect = registry.tenant_directory.lookups
            for_one_tenant = await client.get(
                "/api/tools?tenant_id=DEFAULT", headers=_owner_headers()
            )

    assert catalog.json()["tenants"] == ["DEFAULT", "override", "tenant-1"]
    assert catalog.json()["any_tenant"] is True
    assert "tenants" not in for_one_tenant.json()
    assert registry.tenant_directory.lookups == lookups_on_connect == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [HarborUnavailableError("database is down"), TimeoutError()])
async def test_tenant_choices_fall_back_to_the_configured_tenants(
    tmp_path, failure: Exception
) -> None:
    """A failing or slow tenant directory leaves the configured tenants on offer."""
    registry = McpServer(
        audit=McpAuditLog(path=tmp_path / "audit.jsonl"),
        known_tenants=("DEFAULT",),
        tenant_directory=CountingTenantDirectory([], failure=failure),
    )

    assert await registry.tenant_choices() == ["DEFAULT"]


@pytest.mark.asyncio
async def test_tool_playground_api_applies_effective_tenant_configuration(tmp_path) -> None:
    """The playground applies each tenant's defaults, limits and disabled tools."""
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    keys = tenant_reader("demo", "blocked")
    registry = McpServer(audit=audit, access=keys.service)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration.model_validate(
            {
                "tools": {
                    "vector_search": {
                        "defaults": {"top_k": 3},
                        "limits": {"top_k": 7},
                    }
                },
                "tenants": {
                    "blocked": {
                        "tools": {"vector_search": {"enabled": False}},
                    }
                },
            }
        ),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = _with_keys(create_local_token_verifier(TOKEN), keys)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            catalog = await client.get(
                "/api/tools?tenant_id=demo",
                headers=_owner_headers(),
            )
            blocked_catalog = await client.get(
                "/api/tools?tenant_id=blocked",
                headers=_owner_headers(),
            )
            over_limit = await client.post(
                "/api/tools/call",
                headers=_key_headers(keys),
                json={
                    "name": "vector_search",
                    "arguments": {"query": "harbor", "tenant_id": "demo", "top_k": 8},
                },
            )
            disabled = await client.post(
                "/api/tools/call",
                headers=_key_headers(keys),
                json={
                    "name": "vector_search",
                    "arguments": {"query": "harbor", "tenant_id": "blocked"},
                },
            )
            malformed = await client.post(
                "/api/tools/call",
                headers=_key_headers(keys),
                json={"name": "vector_search", "arguments": []},
            )

    search_schema = next(
        tool["input_schema"] for tool in catalog.json()["tools"] if tool["name"] == "vector_search"
    )
    assert search_schema["properties"]["top_k"]["default"] == 3
    assert search_schema["properties"]["top_k"]["maximum"] == 7
    assert "vector_search" not in {tool["name"] for tool in blocked_catalog.json()["tools"]}
    assert over_limit.status_code == 422
    assert disabled.status_code == 403
    assert malformed.status_code == 422
    assert [entry["outcome"] for entry in audit.entries if "outcome" in entry] == [
        "error",
        "error",
    ]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_the_owner_token_administers_every_tenants_catalog_and_runs_no_tool(
    tmp_path,
) -> None:
    """The owner token administers the server and its catalog, and reads no data.

    The reload reaching the store at all is the point: with no file written yet it
    reports 422, but authorization does not turn it into a 403. The owner may choose any
    tenant's catalog. Its tool calls are refused, in any tenant or none.

    Kills: the owner bound to one tenant's catalog, and a tool call run for the owner.
    """
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    directory = CountingTenantDirectory(["finance"])
    registry = McpServer(audit=audit, known_tenants=("demo",), tenant_directory=directory)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = create_local_token_verifier(TOKEN)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            config_response = await client.get("/api/config", headers=_owner_headers())
            reload_response = await client.post("/api/config/reload", headers=_owner_headers())
            catalog = await client.get("/api/tools", headers=_owner_headers())
            finance = await client.get("/api/tools?tenant_id=finance", headers=_owner_headers())
            call_response = await client.post(
                "/api/tools/call",
                headers=_owner_headers(),
                json={"name": "vector_search", "arguments": {"query": "harbor"}},
            )
            cross_tenant = await client.post(
                "/api/tools/call",
                headers=_owner_headers(),
                json={
                    "name": "vector_search",
                    "arguments": {"query": "harbor", "tenant_id": "other"},
                },
            )

    assert config_response.status_code == 200
    assert reload_response.status_code != 403
    assert catalog.status_code == 200
    assert catalog.json()["tenant_id"] is None
    assert catalog.json()["tenants"] == ["demo", "finance"]
    assert catalog.json()["any_tenant"] is True
    assert catalog.json()["role"] == "owner"
    assert directory.lookups == 1
    assert [tool["name"] for tool in catalog.json()["tools"]] == EXPECTED_READER_TOOLS
    assert finance.status_code == 200
    assert finance.json()["tenant_id"] == "finance"
    assert call_response.status_code == cross_tenant.status_code == 403
    assert (
        call_response.json() == cross_tenant.json() == {"error": "tool calls need a HarborRAG key"}
    )


def _mcp_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _owner_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _with_keys(static: TokenVerifier, keys: CanaryAccess) -> TokenVerifier:
    """Accept the static tokens and, beside them, the HarborRAG keys of ``keys``."""
    return create_composite_verifier([static, create_access_key_verifier(keys.service)])


def _key_headers(keys: CanaryAccess) -> dict[str, str]:
    """Return the bearer header of the ``tenant_reader`` key."""
    return {"Authorization": f"Bearer {keys.keys[READER_KEY]}"}


def _initialize_request() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "harborrag-test", "version": "1"},
        },
    }


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reader_keys_use_the_playground_but_not_the_configuration(tmp_path) -> None:
    """A reader key lists and calls tools for its own tenant only and cannot configure.

    Its own call runs in the key's tenant, so the runtime-less registry answers it with a
    tool error. Another tenant is not found, in the catalog and on the playground.

    Kills: a key's catalog read from token claims, which a key token does not carry.
    """
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    other_tenants = CountingTenantDirectory(["finance"])
    keys = tenant_reader("demo")
    registry = McpServer(audit=audit, tenant_directory=other_tenants, access=keys.service)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = _with_keys(create_local_token_verifier(TOKEN), keys)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")
    reader = _key_headers(keys)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            own_tools = await client.get("/api/tools", headers=reader)
            other_tools = await client.get("/api/tools?tenant_id=finance", headers=reader)
            own_call = await client.post(
                "/api/tools/call",
                headers=reader,
                json={"name": "list_sources", "arguments": {}},
            )
            other_call = await client.post(
                "/api/tools/call",
                headers=reader,
                json={"name": "list_sources", "arguments": {"tenant_id": "finance"}},
            )
            config = await client.get("/api/config", headers=reader)
            reload = await client.post("/api/config/reload", headers=reader)
            owner_config = await client.get("/api/config", headers=_owner_headers())

    assert own_tools.status_code == 200
    assert own_tools.json()["tenant_id"] == "demo"
    assert own_tools.json()["role"] == "reader"
    assert own_tools.json()["tenants"] == ["demo"]
    assert own_tools.json()["any_tenant"] is False
    assert other_tenants.lookups == 0
    assert [tool["name"] for tool in own_tools.json()["tools"]] == EXPECTED_READER_TOOLS
    assert other_tools.status_code == 404
    assert other_tools.json() == {"error": "not_found: not found"}
    assert own_call.status_code == 200
    assert other_call.status_code == 404
    assert config.status_code == 403 and "reader key" in config.json()["error"]
    assert reload.status_code == 403
    assert owner_config.status_code == 200


_TOOL_FAILURES: dict[str, type[Exception]] = {
    "runtime": RuntimeError,
    "value": ValueError,
    "permission": PermissionError,
}


_TOOL_DETAIL = "corpus passage CANARY-7f3a quoted by the tool"
_CAUSE_DETAIL = "backend reply CANARY-91c2"


class _FailingTool(BaseTool):
    """Tool whose own execution fails with messages that quote what it read."""

    spec = ToolSpec(
        "failing_probe",
        "Raise an unexpected internal error in a test.",
        {
            "type": "object",
            "properties": {
                "tenant_id": {"type": "string"},
                "failure": {"type": "string", "enum": sorted(_TOOL_FAILURES)},
            },
            "required": ["tenant_id", "failure"],
            "additionalProperties": False,
        },
        output_schema={"type": "object"},
    )

    async def call(self, arguments, *, principal_id):
        """Raise the requested failure, chained to a connection error."""
        try:
            raise ConnectionError(_CAUSE_DETAIL)
        except ConnectionError as cause:
            raise _TOOL_FAILURES[arguments["failure"]](_TOOL_DETAIL) from cause


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(_TOOL_FAILURES))
async def test_tool_playground_masks_and_logs_a_failure_inside_the_tool(
    tmp_path, caplog, failure
) -> None:
    """A tool failure answers 500 with its type only; the log names it without content."""
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    keys = tenant_reader("demo")
    registry = McpServer(tools=[_FailingTool()], audit=audit, access=keys.service)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    registry.configuration = configuration
    verifier = _with_keys(create_local_token_verifier(TOKEN), keys)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")

    with caplog.at_level(logging.ERROR, logger="harborrag.mcp.server.http"):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                response = await client.post(
                    "/api/tools/call",
                    headers=_key_headers(keys),
                    json={
                        "name": "failing_probe",
                        "arguments": {"tenant_id": "demo", "failure": failure},
                    },
                )

    raised = _TOOL_FAILURES[failure]
    assert response.status_code == 500
    assert response.json()["error"] == f"tool execution failed ({raised.__name__})"
    assert "CANARY" not in response.text
    (record,) = [record for record in caplog.records if record.levelno >= logging.ERROR]
    logged = caplog.text
    assert "CANARY" not in logged
    assert record.exc_info is None
    assert "failing_probe" in logged
    assert raised.__name__ in logged
    assert "ConnectionError" in logged
    assert "test_http_server.py" in logged


class _UnwritableAudit(McpAuditLog):
    """An audit trail whose every attempt fails to be written."""

    def start(
        self,
        tool: str,
        arguments: dict[str, object],
        *,
        principal_id: str,
        tenant_id: str | None = None,
    ) -> str:
        """Fail to record the attempt, as a full disk does."""
        del tool, arguments, principal_id, tenant_id
        raise OSError("no space left on the audit volume")


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed", "logged"),
    [
        ("SENTINEL-typed-name", "unknown"),
        ("vector_search\nERROR SENTINEL forged line", "unknown"),
        ("vector_search", "vector_search"),
    ],
    ids=["unknown", "newline", "served"],
)
async def test_the_playground_logs_only_the_names_of_its_own_tools(
    caplog: pytest.LogCaptureFixture, typed: str, logged: str
) -> None:
    """A call that fails before its tool is found logs a served name or ``unknown``.

    Only a failed audit write makes a call to an unknown tool a server failure.

    Kills: the name logged as the caller typed it, which writes the caller's text to the
    log and lets a line break in it forge a log line.
    """
    access = canary_access()
    app, registry = served_app(access)
    registry.audit = _UnwritableAudit()

    with caplog.at_level(logging.DEBUG):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                response = await client.post(
                    "/api/tools/call",
                    headers={"Authorization": f"Bearer {access.keys['hr.user']}"},
                    json={"name": typed, "arguments": {"query": "leave policy"}},
                )

    assert response.status_code == 500
    assert "SENTINEL" not in caplog.text
    failures = [record for record in caplog.records if record.levelno >= logging.ERROR]
    (message,) = [record.getMessage() for record in failures]
    assert message.startswith(f"MCP playground tool {logged} failed with OSError\n")


class _TokenEchoingVerifier:
    """Verifier that fails with the presented token in its message."""

    async def verify_token(self, token: str) -> None:
        """Fail with the presented token in the message."""
        raise RuntimeError(f"key store rejected {token}")


@pytest.mark.asyncio
async def test_a_failing_verifier_denies_the_request_and_keeps_the_token_out_of_the_log(
    tmp_path, caplog
) -> None:
    """A verifier that raises answers 401 and its message never reaches the log."""
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    registry = McpServer(audit=audit)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    server = create_mcp_server(registry=registry, auth=create_local_token_verifier(TOKEN))
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(_TokenEchoingVerifier()),
    )
    app = server.http_app(path="/mcp")

    with caplog.at_level(logging.DEBUG, logger="harborrag.mcp.server.http"):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                response = await client.get("/api/tools", headers=_owner_headers())

    assert response.status_code == 401
    assert response.json()["error"] == "invalid API key"
    assert "RuntimeError" in caplog.text
    assert TOKEN not in caplog.text
    assert [record for record in caplog.records if record.exc_info] == []


@pytest.mark.asyncio
async def test_tool_playground_refuses_a_body_nested_too_deep_to_parse(tmp_path) -> None:
    """A body nested too deep to parse answers 422 and audits nothing."""
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    registry = McpServer(audit=audit)
    configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=audit,
        environment={},
    )
    verifier = create_local_token_verifier(TOKEN)
    server = create_mcp_server(registry=registry, auth=verifier)
    register_http_routes(
        server,
        mcp_path="/mcp",
        registry=registry,
        configuration=configuration,
        access=RouteAccess(verifier),
    )
    app = server.http_app(path="/mcp")
    depth = 50_000

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/api/tools/call",
                headers={**_owner_headers(), "Content-Type": "application/json"},
                content="[" * depth + "]" * depth,
            )

    assert response.status_code == 422
    assert audit.entries == []
