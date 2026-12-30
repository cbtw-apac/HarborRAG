from __future__ import annotations

import argparse
import contextlib
import json
from io import StringIO
from pathlib import Path

import pytest
from catalog_support import EXPECTED_READER_TOOLS

from harborrag_engine.tools.base import BaseTool, ToolSpec
from harborrag_mcp_server.server import call_tool, create_mcp_server, list_tools
from harborrag_mcp_server.server.base import BaseMcpServer
from harborrag_mcp_server.server.server import McpServer

pytestmark = pytest.mark.unit


def test_package_exposes_the_mcp_server_namespace() -> None:
    import harborrag_mcp_server

    assert harborrag_mcp_server.create_mcp_server is create_mcp_server


def test_module_check_lists_all_tools(tmp_path, monkeypatch, capsys) -> None:
    from harborrag_mcp_server.__main__ import main

    monkeypatch.chdir(tmp_path)
    assert main(["--check"]) == 0
    assert json.loads(capsys.readouterr().out) == EXPECTED_READER_TOOLS


def test_module_rejects_interactive_stdio_with_guidance(monkeypatch, capsys) -> None:
    import harborrag_mcp_server.__main__ as cli

    class InteractiveInput(StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(cli.sys, "stdin", InteractiveInput())

    with pytest.raises(SystemExit, match="2"):
        cli.main([])

    error = capsys.readouterr().err
    assert "must be launched by an MCP client" in error
    assert "--check" in error


def test_module_runs_stdio_when_launched_with_a_pipe(monkeypatch) -> None:
    import harborrag_mcp_server.__main__ as cli

    calls: list[tuple[str, bool]] = []

    class PipedInput(StringIO):
        def isatty(self) -> bool:
            return False

    class FakeTransport:
        def run(self, *, transport: str, show_banner: bool) -> None:
            calls.append((transport, show_banner))

    monkeypatch.setattr(cli.sys, "stdin", PipedInput())
    monkeypatch.setattr(cli, "create_mcp_server", lambda **kwargs: FakeTransport())

    assert cli.main([]) == 0
    assert calls == [("stdio", False)]


def test_module_http_requires_a_strong_bearer_token(monkeypatch, capsys) -> None:
    import harborrag_mcp_server.__main__ as cli

    monkeypatch.delenv("HARBORRAG_MCP_BEARER_TOKEN", raising=False)

    with pytest.raises(SystemExit, match="2"):
        cli.main(["--transport", "http"])

    assert "HARBORRAG_MCP_BEARER_TOKEN" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("host", "address"),
    [
        ("127.0.0.1", "http://127.0.0.1:8010"),
        ("localhost", "http://localhost:8010"),
        ("::1", "http://[::1]:8010"),
        ("192.0.2.10", "http://192.0.2.10:8010"),
    ],
)
def test_start_up_lines_give_the_address_of_a_bind_a_client_can_open(
    host: str, address: str
) -> None:
    import harborrag_mcp_server.__main__ as cli

    arguments = argparse.Namespace(host=host, port=8010, path="/mcp")

    assert cli._announcement(arguments, ui=False) == [
        f"HarborRAG MCP UI: {address}/",
        f"HarborRAG MCP endpoint: {address}/mcp",
    ]
    assert cli._announcement(arguments, ui=True) == [
        f"HarborRAG Explorer MCP endpoint: {address}/mcp"
    ]


@pytest.mark.parametrize("host", ["0.0.0.0", "::"])
@pytest.mark.parametrize("ui", [False, True])
def test_start_up_line_gives_no_address_for_a_bind_to_every_interface(
    host: str, *, ui: bool
) -> None:
    import harborrag_mcp_server.__main__ as cli

    arguments = argparse.Namespace(host=host, port=8010, path="/mcp")

    (line,) = cli._announcement(arguments, ui=ui)

    assert "http://" not in line
    assert host not in line
    assert "port 8010" in line
    assert "/mcp" in line


@pytest.mark.asyncio
async def test_factory_registers_tools_on_real_fastmcp_transport() -> None:
    fastmcp = pytest.importorskip("fastmcp")

    with pytest.raises(RuntimeError, match="requires authentication"):
        create_mcp_server()
    with pytest.raises(ValueError, match="requires a runtime"):
        create_mcp_server(
            allow_unauthenticated_local=True,
            manage_runtime_lifecycle=True,
        )

    transport = create_mcp_server(allow_unauthenticated_local=True)
    async with fastmcp.Client(transport) as client:
        tools = await client.list_tools()

    assert type(transport).__module__.startswith("fastmcp.")
    assert [tool.name for tool in tools] == EXPECTED_READER_TOOLS
    assert tools[0].input_schema["required"] == ["query", "tenant_id"]

    path = next(tool for tool in tools if tool.name == "graph_path_search")
    assert path.input_schema["additionalProperties"] is False
    assert set(path.input_schema["properties"]) == {
        "start_node",
        "end_node",
        "relationship_types",
        "direction",
        "max_depth",
        "max_paths",
        "tenant_id",
    }
    assert path.annotations is not None
    assert path.annotations.read_only_hint is True
    assert path.annotations.destructive_hint is False
    assert path.annotations.idempotent_hint is True
    assert path.annotations.open_world_hint is False
    assert path.output_schema is not None

    describe = next(tool for tool in tools if tool.name == "describe_graph")
    assert describe.input_schema["additionalProperties"] is False
    assert set(describe.input_schema["properties"]) == set()
    assert describe.annotations is not None
    assert describe.annotations.read_only_hint is True
    assert describe.annotations.destructive_hint is False
    assert describe.annotations.idempotent_hint is True
    assert describe.annotations.open_world_hint is False
    assert describe.output_schema is not None


class BrokenTool(BaseTool):
    spec = ToolSpec("broken", "broken", output_schema={"type": "object"})

    async def call(self, arguments, *, principal_id):
        return await super().call(arguments, principal_id=principal_id)


class BrokenServer(BaseMcpServer):
    def list_tools(self):
        return super().list_tools()

    async def call_tool(self, name, arguments=None, *, principal_id="in-process"):
        return await super().call_tool(name, arguments, principal_id=principal_id)


class InvalidOutputTool(BaseTool):
    spec = ToolSpec(
        "invalid_output",
        "Return an invalid result.",
        output_schema={
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"const": True}},
            "additionalProperties": False,
        },
    )

    async def call(self, arguments, *, principal_id):
        del arguments, principal_id
        return {"ok": False}


@pytest.mark.asyncio
async def test_mcp_base_methods_raise():
    with pytest.raises(NotImplementedError):
        await BrokenTool().call({}, principal_id="test")
    with pytest.raises(NotImplementedError):
        BrokenServer().list_tools()
    with pytest.raises(NotImplementedError):
        await BrokenServer().call_tool("x")


@pytest.mark.asyncio
async def test_server_rejects_tool_output_that_breaks_its_advertised_schema() -> None:
    server = McpServer(tools=[InvalidOutputTool()])

    with pytest.raises(RuntimeError, match="invalid output"):
        await server.call_tool("invalid_output")


@pytest.mark.asyncio
async def test_mcp_registry_exposes_retrieval_tools():
    spec = ToolSpec("tool", "description")
    assert spec.input_schema == {"type": "object"}
    server = McpServer()
    assert [tool.name for tool in server.list_tools()] == EXPECTED_READER_TOOLS
    assert [item["name"] for item in list_tools()] == EXPECTED_READER_TOOLS
    result = await server.call_tool(
        "vector_search",
        {"query": "harbor", "tenant_id": "demo"},
    )
    assert result == {
        "ok": False,
        "error": "vector retrieval backend is not configured",
        "error_code": "not_configured",
    }
    with pytest.raises(ValueError):
        await server.call_tool("missing")
    with pytest.raises(ValueError):
        await call_tool("missing")


def test_audit_log_records_tool_calls():
    from harborrag_mcp_server.audit import McpAuditLog

    log = McpAuditLog()
    invocation_id = log.start(
        "harborrag_health_check",
        {},
        principal_id="subject-1",
    )
    log.finish(
        invocation_id,
        "harborrag_health_check",
        principal_id="subject-1",
        outcome="success",
    )

    assert [entry["event"] for entry in log.entries] == [
        "tool_invocation_attempted",
        "tool_invocation_completed",
    ]
    assert {entry["principal_id"] for entry in log.entries} == {"subject-1"}
    assert log.entries[0]["arguments_sha256"]
    assert log.entries[1]["outcome"] == "success"


def test_tool_policy_enforces_result_budget():
    from harborrag_mcp_server.policy import McpToolPolicy

    policy = McpToolPolicy(max_results=2)
    policy.check_results(2)
    with pytest.raises(ValueError, match="MCP result budget exceeded"):
        policy.check_results(3)

    default_policy = McpToolPolicy()
    assert default_policy.max_results == 20
    assert default_policy.allow_ingestion is False


def test_tool_policy_enforces_declared_input_schema():
    from harborrag_mcp_server.policy import McpToolPolicy

    spec = ToolSpec(
        "search",
        "Search.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1}},
            "required": ["query"],
            "additionalProperties": False,
        },
    )
    policy = McpToolPolicy()

    policy.check_call(spec, {"query": "release"})
    with pytest.raises(ValueError, match="do not match"):
        policy.check_call(spec, {})
    with pytest.raises(ValueError, match="do not match"):
        policy.check_call(spec, {"query": "release", "token": "not-allowed"})


@pytest.mark.asyncio
async def test_call_tool_facade_records_an_audit_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import harborrag_mcp_server.server.server as server_module
    from harborrag_mcp_server.audit import McpAuditLog

    fresh_audit = McpAuditLog()
    monkeypatch.setattr(server_module, "_default_audit_log", fresh_audit)

    result = await call_tool(
        "vector_search",
        {"query": "harbor", "tenant_id": "demo"},
    )

    assert result["ok"] is False
    assert [entry["event"] for entry in fresh_audit.entries] == [
        "tool_invocation_attempted",
        "tool_invocation_completed",
    ]
    assert fresh_audit.entries[-1]["outcome"] == "error"
    assert fresh_audit.entries[-1]["error_type"] == "ToolReportedError"


@pytest.mark.asyncio
async def test_call_tool_records_audit_entry_even_when_tool_raises() -> None:
    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.policy import McpToolPolicy

    server = McpServer(tools=[BrokenTool()], policy=McpToolPolicy(), audit=McpAuditLog())

    with pytest.raises(NotImplementedError):
        await server.call_tool("broken")

    assert [entry["event"] for entry in server.audit.entries] == [
        "tool_invocation_attempted",
        "tool_invocation_completed",
    ]
    assert server.audit.entries[-1]["outcome"] == "error"
    assert server.audit.entries[-1]["error_type"] == "NotImplementedError"


@pytest.mark.asyncio
async def test_call_tool_facade_rejects_policy_violation_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import harborrag_mcp_server.server.server as server_module
    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.policy import McpToolPolicy

    strict_policy = McpToolPolicy(max_results=0)
    fresh_audit = McpAuditLog()
    monkeypatch.setattr(server_module, "_default_policy", strict_policy)
    monkeypatch.setattr(server_module, "_default_audit_log", fresh_audit)

    with pytest.raises(ValueError, match="MCP result budget exceeded"):
        await call_tool(
            "vector_search",
            {"query": "harbor", "tenant_id": "demo"},
        )

    assert fresh_audit.entries[-1]["outcome"] == "error"
    assert fresh_audit.entries[-1]["error_type"] == "ValueError"


def test_request_principal_requires_reader_or_owner_role(monkeypatch) -> None:
    from types import SimpleNamespace

    dependencies = pytest.importorskip("fastmcp.server.dependencies")

    from harborrag_mcp_server.server import _request_principal_id

    reader = SimpleNamespace(
        claims={"sub": "reader-1", "role": "reader", "tenants": ["demo"]}, client_id="client"
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: reader)
    assert _request_principal_id("demo") == "reader-1"
    with pytest.raises(PermissionError, match="requested tenant"):
        _request_principal_id("other")

    invalid = SimpleNamespace(claims={"sub": "guest-1", "role": "guest"}, client_id="client")
    monkeypatch.setattr(dependencies, "get_access_token", lambda: invalid)
    with pytest.raises(PermissionError, match="reader or owner"):
        _request_principal_id()

    owner = SimpleNamespace(
        claims={"sub": "owner-1", "role": "owner", "tenants": ["demo"]},
        client_id="client",
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: owner)
    assert _request_principal_id("demo") == "owner-1"
    with pytest.raises(PermissionError, match="requested tenant"):
        _request_principal_id("other")

    global_owner = SimpleNamespace(
        claims={"sub": "global-owner", "role": "owner", "tenants": ["*"]},
        client_id="client",
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: global_owner)
    assert _request_principal_id("other") == "global-owner"


def test_a_tenant_grant_never_reaches_another_tenants_data() -> None:
    from types import SimpleNamespace

    from harborrag_mcp_server.server.http_auth import Unauthorized, authorize_request_tenant

    request = SimpleNamespace(state=SimpleNamespace(allowed_tenants=frozenset({"demo"})))
    authorize_request_tenant(request, "demo")
    with pytest.raises(Unauthorized, match="requested tenant"):
        authorize_request_tenant(request, "other")
    with pytest.raises(Unauthorized, match="requested tenant"):
        authorize_request_tenant(request, "*")


def test_administration_follows_the_admin_scope_not_the_tenant_binding() -> None:
    """Binding the local token to one tenant scopes its reads, not its rights.

    ``HARBORRAG_MCP_READER_TENANT_ID`` exists so a shared single-tenant corpus can
    be read without source ACLs. Reading it as an admin demotion locked the owner
    out of the configuration API with a perfectly valid bearer token.
    """
    from types import SimpleNamespace

    from harborrag_mcp_server.server.http_auth import (
        ADMIN_SCOPE,
        Unauthorized,
        authorize_administration,
        request_tenant_default,
    )

    bound_owner = SimpleNamespace(
        state=SimpleNamespace(
            allowed_tenants=frozenset({"demo"}),
            token_scopes=frozenset({"mcp:read", ADMIN_SCOPE}),
        )
    )
    authorize_administration(bound_owner)
    assert request_tenant_default(bound_owner) == "demo"

    reader = SimpleNamespace(
        state=SimpleNamespace(
            allowed_tenants=frozenset({"demo"}),
            token_scopes=frozenset({"mcp:read"}),
        )
    )
    with pytest.raises(Unauthorized, match="administer"):
        authorize_administration(reader)

    unbound_owner = SimpleNamespace(
        state=SimpleNamespace(allowed_tenants=frozenset({"*"}), token_scopes=frozenset())
    )
    authorize_administration(unbound_owner)
    assert request_tenant_default(unbound_owner) is None


def test_the_transport_masks_details_of_an_unexpected_failure() -> None:
    """A driver or filesystem error must not be narrated to the MCP client.

    FastMCP defaults ``mask_error_details`` off, which relays any exception
    escaping a tool as ``Error calling tool 'x': {exc}`` -- enough to leak a
    connection URL or a server path. The HTTP route already masks; the MCP
    transport has to agree. FastMCP keeps the resolved setting private, so the
    test reads the private attribute.
    """
    pytest.importorskip("fastmcp")

    transport = create_mcp_server(allow_unauthenticated_local=True)

    assert transport._mask_error_details is True


@pytest.mark.asyncio
async def test_a_refused_request_is_audited_before_it_is_rejected(monkeypatch) -> None:
    """A token probing another tenant is exactly what the trail exists to show.

    Resolving the principal as a call argument put it before ``call_tool``, so
    an authorization refusal produced no audit record at all. The test uses the
    tenant-scoped ``list_sources``, because ``describe_graph`` declares no tenant
    and cannot express this refusal. The refusal arrives as a ToolError so the
    masked transport still names it.
    """
    from types import SimpleNamespace

    dependencies = pytest.importorskip("fastmcp.server.dependencies")

    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    intruder = SimpleNamespace(
        claims={"sub": "reader-1", "role": "reader", "tenants": ["demo"]},
        client_id="client",
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: intruder)
    server = McpServer(audit=McpAuditLog())
    handler = _tool_handler(server, "list_sources")

    with pytest.raises(ToolError, match="requested tenant"):
        await handler(tenant_id="someone-else")

    entries = server.audit.entries
    assert [entry["event"] for entry in entries] == [
        "tool_invocation_attempted",
        "tool_invocation_completed",
    ]
    assert entries[-1]["error_type"] == "PermissionError"
    assert entries[-1]["outcome"] == "error"
    assert all(entry["principal_id"] == "reader-1" for entry in entries)


@pytest.mark.asyncio
async def test_describe_graph_needs_no_tenant_on_the_default_transports(monkeypatch) -> None:
    """The one tool that declares no tenant must not be refused for lacking one.

    ``describe_graph`` is advertised as the call to make first, with no
    arguments, and its schema forbids a ``tenant_id`` -- so a client could not
    supply one even to work around a demand for it. Requiring a bound tenant
    refused it outright on stdio (no token) and under the wildcard grant the
    local HTTP transport mints, leaving it reachable only from an API key
    carrying exactly one concrete tenant.
    """
    from types import SimpleNamespace

    dependencies = pytest.importorskip("fastmcp.server.dependencies")

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    handler = _tool_handler(McpServer(audit=McpAuditLog()), "describe_graph")

    monkeypatch.setattr(dependencies, "get_access_token", lambda: None)
    assert (await handler())["versions"]

    wildcard = SimpleNamespace(
        claims={"sub": "reader-1", "role": "reader", "tenants": ["*"]}, client_id="client"
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: wildcard)
    assert (await handler())["versions"]


@pytest.mark.asyncio
async def test_a_tenant_free_tool_still_refuses_a_token_without_a_read_role(monkeypatch) -> None:
    """Skipping the tenant binding must not skip authorizing the principal."""
    from types import SimpleNamespace

    dependencies = pytest.importorskip("fastmcp.server.dependencies")

    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    writer = SimpleNamespace(
        claims={"sub": "writer-1", "role": "writer", "tenants": ["*"]}, client_id="client"
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: writer)
    server = McpServer(audit=McpAuditLog())
    handler = _tool_handler(server, "describe_graph")

    with pytest.raises(ToolError, match="reader or owner"):
        await handler()

    assert server.audit.entries[-1]["error_type"] == "PermissionError"


@pytest.mark.asyncio
async def test_the_audit_records_which_tenant_a_call_touched() -> None:
    """The first question asked of a trail, and it could not answer it.

    The ``vector_search`` call is rejected for its missing query; the point is
    that the attempt is recorded against the tenant it aimed at. ``describe_graph``
    takes no tenant, and ``vector_search`` records the canonical stripped value
    that drove policy and validation.
    """
    from harborrag_mcp_server.audit import McpAuditLog

    log = McpAuditLog()
    server = McpServer(audit=log)

    await server.call_tool("describe_graph", {}, principal_id="reader-1")
    with contextlib.suppress(Exception):
        await server.call_tool("vector_search", {"tenant_id": "  ACME  "}, principal_id="reader-1")

    tenants = [entry["tenant_id"] for entry in log.entries]
    assert tenants[0] is None
    assert "ACME" in tenants


@pytest.mark.asyncio
async def test_a_refused_cross_tenant_call_is_audited_under_the_tenant_it_asked_for(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from fastmcp.exceptions import ToolError
    from fastmcp.server import dependencies

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    reader = SimpleNamespace(
        claims={"sub": "reader-1", "role": "reader", "tenants": ["acme"]}, client_id="client"
    )
    monkeypatch.setattr(dependencies, "get_access_token", lambda: reader)
    server = McpServer(audit=McpAuditLog())

    with pytest.raises(ToolError, match="not authorized for the requested tenant"):
        await _tool_handler(server, "vector_search")(tenant_id=" globex ", query="harbor")

    assert [entry["tenant_id"] for entry in server.audit.entries] == ["globex", "globex"]
    assert {entry["principal_id"] for entry in server.audit.entries} == {"reader-1"}
    assert server.audit.entries[-1]["error_type"] == "PermissionError"


def test_a_relative_audit_path_does_not_follow_the_launch_directory(tmp_path, monkeypatch) -> None:
    """An MCP client picks the working directory; the trail must not move.

    A relative path also meant the owner-only directory rules the writer
    enforces landed wherever the client happened to start the server.
    """
    from harborrag_mcp_server.audit import McpAuditLog

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    log = McpAuditLog(path=Path(".harborrag/mcp-audit.jsonl"))

    assert log.path is not None
    assert log.path.is_absolute()
    assert log.path == tmp_path / ".harborrag/mcp-audit.jsonl"


def test_an_absolute_audit_path_is_left_alone(tmp_path) -> None:
    from harborrag_mcp_server.audit import McpAuditLog

    chosen = tmp_path / "audit.jsonl"

    assert McpAuditLog(path=chosen).path == chosen


def test_one_predicate_decides_whether_a_result_failed() -> None:
    """The audit and the MCP handler disagreed about status == "error"."""
    from harborrag_mcp_server.server.base import tool_reported_error

    assert tool_reported_error({"ok": False}) is True
    assert tool_reported_error({"status": "error"}) is True
    assert tool_reported_error({"ok": True}) is False
    assert tool_reported_error({"results": []}) is False


class FailingProbe(BaseTool):
    """A tool whose every failure is internal and must not reach a client verbatim."""

    spec = ToolSpec(
        "failing_probe",
        "Raise an unexpected internal error in a test.",
        {
            "type": "object",
            "properties": {
                "tenant_id": {"type": "string"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 5},
                "failure": {"type": "string", "enum": ["runtime", "type", "value", "permission"]},
            },
            "required": ["tenant_id"],
            "additionalProperties": False,
        },
        output_schema={"type": "object"},
    )

    async def call(self, arguments, *, principal_id):
        failure = {
            "runtime": RuntimeError,
            "type": TypeError,
            "value": ValueError,
            "permission": PermissionError,
        }[arguments.get("failure", "runtime")]
        raise failure("postgresql://user:secret@db/harbor is unreachable")


@pytest.mark.asyncio
async def test_caller_correctable_errors_survive_the_masked_transport(tmp_path) -> None:
    """Schema, disabled-tool and tenant refusals are what a model corrects from.

    ``mask_error_details`` reduced them to "Error calling tool 'x'"; an
    unexpected failure must still be masked.
    """
    import fastmcp
    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.configuration import McpConfigurationStore

    config_path = tmp_path / "mcp.yaml"
    config_path.write_text(
        "version: 1\ntenants:\n  blocked:\n    tools:\n      failing_probe:\n"
        "        enabled: false\n",
        encoding="utf-8",
    )
    registry = McpServer(tools=[FailingProbe()], audit=McpAuditLog())
    registry.configuration = McpConfigurationStore.load(
        path=config_path, specs=registry.list_tools(), audit=registry.audit, environment={}
    )
    transport = create_mcp_server(registry=registry, allow_unauthenticated_local=True)

    async with fastmcp.Client(transport) as client:
        with pytest.raises(ToolError, match=r"do not match the tool schema\. top_k: "):
            await client.call_tool("failing_probe", {"tenant_id": "demo", "top_k": 50})
        with pytest.raises(ToolError, match="failing_probe is disabled"):
            await client.call_tool("failing_probe", {"tenant_id": "blocked"})
        masked = []
        for failure in ("runtime", "type", "value", "permission"):
            with pytest.raises(ToolError) as raised:
                await client.call_tool("failing_probe", {"tenant_id": "demo", "failure": failure})
            masked.append(str(raised.value))

    assert all("secret" not in message for message in masked)
    assert [entry["error_type"] for entry in registry.audit.entries[1::2]] == [
        "ValueError",
        "PermissionError",
        "RuntimeError",
        "TypeError",
        "ValueError",
        "PermissionError",
    ]


class ReportingFailureProbe(BaseTool):
    """A tool that reports its own failure with an error code."""

    spec = ToolSpec(
        "reporting_failure_probe",
        "Report a tool failure with an error code in a test.",
        {
            "type": "object",
            "properties": {"tenant_id": {"type": "string"}},
            "required": ["tenant_id"],
            "additionalProperties": False,
        },
        output_schema={"type": "object"},
    )

    async def call(self, arguments, *, principal_id):
        return {
            "ok": False,
            "error": "No content has been ingested yet, so there is nothing to search",
            "error_code": "no_indexed_content",
        }


@pytest.mark.asyncio
async def test_a_reported_tool_failure_reaches_the_client_with_its_error_code() -> None:
    import fastmcp
    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog

    registry = McpServer(tools=[ReportingFailureProbe()], audit=McpAuditLog())
    transport = create_mcp_server(registry=registry, allow_unauthenticated_local=True)

    async with fastmcp.Client(transport) as client:
        with pytest.raises(ToolError) as raised:
            await client.call_tool("reporting_failure_probe", {"tenant_id": "demo"})

    assert str(raised.value) == (
        "no_indexed_content: No content has been ingested yet, so there is nothing to search"
    )


@pytest.mark.asyncio
async def test_a_tenant_refused_by_the_access_policy_is_reported(tmp_path) -> None:
    import fastmcp
    from fastmcp.exceptions import ToolError

    from harborrag_engine.tools.dispatcher import ToolInvoker
    from harborrag_mcp_server.audit import McpAuditLog

    class DenyBlocked:
        def allowed(self, context, name):
            return str(context.access.tenant_id) != "blocked"

    invoker = ToolInvoker([FailingProbe()], access_policy=DenyBlocked())
    registry = McpServer(invoker=invoker, audit=McpAuditLog())
    transport = create_mcp_server(registry=registry, allow_unauthenticated_local=True)

    async with fastmcp.Client(transport) as client:
        with pytest.raises(ToolError, match="failing_probe is disabled"):
            await client.call_tool("failing_probe", {"tenant_id": "blocked"})
