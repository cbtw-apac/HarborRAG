"""The MCP server: the CLI, the FastMCP factory, the registry, policy and audit."""

from __future__ import annotations

import argparse
import contextlib
import json
from io import StringIO
from pathlib import Path

import pytest
from acl_support import (
    CanaryAccess,
    canary_access,
    reader_callers,
    reader_context,
    tenant_reader,
)
from catalog_support import EXPECTED_READER_TOOLS

from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import TENANT_B
from harborrag_engine.tools.base import BaseTool, ToolSpec
from harborrag_mcp_server.server import call_tool, create_mcp_server, list_tools
from harborrag_mcp_server.server.base import BaseMcpServer
from harborrag_mcp_server.server.server import McpServer

pytestmark = pytest.mark.unit


def test_package_exposes_the_mcp_server_namespace() -> None:
    """The package root re-exports the server factory."""
    import harborrag_mcp_server

    assert harborrag_mcp_server.create_mcp_server is create_mcp_server


def test_module_check_lists_all_tools(tmp_path, monkeypatch, capsys) -> None:
    """``--check`` prints the reader catalog's tool names in order."""
    from harborrag_mcp_server.__main__ import main

    monkeypatch.chdir(tmp_path)
    assert main(["--check"]) == 0
    assert json.loads(capsys.readouterr().out) == EXPECTED_READER_TOOLS


def test_module_rejects_interactive_stdio_with_guidance(monkeypatch, capsys) -> None:
    """A terminal on stdin exits with guidance instead of waiting for a client."""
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


@pytest.mark.acl
def test_module_runs_stdio_when_launched_with_a_pipe(monkeypatch) -> None:
    """A piped stdin with a HarborRAG key runs the stdio transport for that key, bannerless.

    Kills: a stdio server composed without a caller source for its key.
    """
    import harborrag_mcp_server.__main__ as cli

    calls: list[tuple[str, bool]] = []
    factory_options: dict[str, object] = {}

    class PipedInput(StringIO):
        def isatty(self) -> bool:
            return False

    class FakeTransport:
        def run(self, *, transport: str, show_banner: bool) -> None:
            calls.append((transport, show_banner))

    def factory(**kwargs: object) -> FakeTransport:
        factory_options.update(kwargs)
        return FakeTransport()

    monkeypatch.setattr(cli.sys, "stdin", PipedInput())
    monkeypatch.setattr(cli, "create_mcp_server", factory)
    monkeypatch.setenv("HARBORRAG_MCP_API_KEY", generate_key("dev").raw_key)

    assert cli.main([]) == 0
    assert calls == [("stdio", False)]
    assert callable(factory_options["callers"])
    assert factory_options["auth"] is None


def test_module_http_requires_a_strong_bearer_token(monkeypatch, capsys) -> None:
    """The HTTP transport refuses to start without a bearer token."""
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
    """A concrete bind address is announced as a URL a client can open."""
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
    """A bind to every interface is announced by port and path, not by a URL."""
    import harborrag_mcp_server.__main__ as cli

    arguments = argparse.Namespace(host=host, port=8010, path="/mcp")

    (line,) = cli._announcement(arguments, ui=ui)

    assert "http://" not in line
    assert host not in line
    assert "port 8010" in line
    assert "/mcp" in line


@pytest.mark.asyncio
async def test_factory_registers_tools_on_real_fastmcp_transport() -> None:
    """FastMCP lists every reader tool with its schemas, annotations and output schema."""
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
    assert tools[0].input_schema["required"] == ["query"]

    context = next(tool for tool in tools if tool.name == "get_document_context")
    assert context.input_schema["additionalProperties"] is False
    assert set(context.input_schema["properties"]) == {
        "document_id",
        "expected_document_version_id",
        "anchor_chunk_id",
        "anchor_section_path",
        "cursor",
        "limit",
        "include_outline",
        "tenant_id",
    }
    assert context.annotations is not None
    assert context.annotations.read_only_hint is True
    assert context.annotations.destructive_hint is False
    assert context.annotations.idempotent_hint is True
    assert context.annotations.open_world_hint is False
    assert context.output_schema is not None

    whoami = next(tool for tool in tools if tool.name == "whoami")
    assert whoami.input_schema["additionalProperties"] is False
    assert set(whoami.input_schema["properties"]) == set()
    assert whoami.annotations is not None
    assert whoami.annotations.read_only_hint is True
    assert whoami.annotations.destructive_hint is False
    assert whoami.annotations.idempotent_hint is True
    assert whoami.annotations.open_world_hint is False
    assert whoami.output_schema is not None


class BrokenTool(BaseTool):
    """A tool that leaves ``call`` to the abstract base."""

    spec = ToolSpec("broken", "broken", output_schema={"type": "object"})

    async def call(self, arguments, *, principal_id):
        """Defer to the abstract base, which raises."""
        return await super().call(arguments, principal_id=principal_id)


class BrokenServer(BaseMcpServer):
    """A server that leaves both methods to the abstract base."""

    def list_tools(self):
        """Defer to the abstract base, which raises."""
        return super().list_tools()

    async def call_tool(self, name, arguments=None, *, caller=None, context=None):
        """Defer to the abstract base, which raises."""
        return await super().call_tool(name, arguments, caller=caller, context=context)


class InvalidOutputTool(BaseTool):
    """A tool whose result breaks its own output schema."""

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
        """Return a failure its output schema does not allow."""
        del arguments, principal_id
        return {"ok": False}


@pytest.mark.asyncio
async def test_mcp_base_methods_raise():
    """The abstract tool and server methods raise ``NotImplementedError``."""
    with pytest.raises(NotImplementedError):
        await BrokenTool().call({}, principal_id="test")
    with pytest.raises(NotImplementedError):
        BrokenServer().list_tools()
    with pytest.raises(NotImplementedError):
        await BrokenServer().call_tool("x")


@pytest.mark.asyncio
async def test_server_rejects_tool_output_that_breaks_its_advertised_schema() -> None:
    """A result that breaks the advertised output schema is refused."""
    server = McpServer(tools=[InvalidOutputTool()])

    with pytest.raises(RuntimeError, match="invalid output"):
        await server.call_tool("invalid_output", context=reader_context("tenant-1"))


@pytest.mark.asyncio
async def test_mcp_registry_exposes_retrieval_tools():
    """The registry and the module facade list the catalog and refuse unknown tools."""
    spec = ToolSpec("tool", "description")
    assert spec.input_schema == {"type": "object"}
    server = McpServer()
    assert [tool.name for tool in server.list_tools()] == EXPECTED_READER_TOOLS
    assert [item["name"] for item in list_tools()] == EXPECTED_READER_TOOLS
    result = await server.call_tool(
        "vector_search",
        {"query": "harbor", "tenant_id": "demo"},
        context=reader_context("demo"),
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
    """Each call leaves an attempted and a completed entry with a hashed argument set."""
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
    """The policy refuses a result list longer than its limit, 20 by default."""
    from harborrag_mcp_server.policy import McpToolPolicy

    policy = McpToolPolicy(max_results=2)
    policy.check_results(2)
    with pytest.raises(ValueError, match="MCP result budget exceeded"):
        policy.check_results(3)

    default_policy = McpToolPolicy()
    assert default_policy.max_results == 20
    assert default_policy.allow_ingestion is False


def test_tool_policy_enforces_declared_input_schema():
    """The policy refuses arguments that are missing or not in the schema."""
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


@pytest.mark.acl
@pytest.mark.asyncio
async def test_call_tool_facade_records_an_audit_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module facade carries no caller, so its call is refused and audited.

    Kills: a refusal without an audit record, and the facade running a tool for nobody.
    """
    import harborrag_mcp_server.server.server as server_module
    from harborrag_mcp_server.audit import McpAuditLog

    fresh_audit = McpAuditLog()
    monkeypatch.setattr(server_module, "_default_audit_log", fresh_audit)

    with pytest.raises(HarborAuthError):
        await call_tool("vector_search", {"query": "harbor", "tenant_id": "demo"})

    assert [entry["event"] for entry in fresh_audit.entries] == [
        "tool_invocation_attempted",
        "tool_invocation_completed",
    ]
    assert fresh_audit.entries[-1]["outcome"] == "error"
    assert fresh_audit.entries[-1]["error_type"] == "HarborAuthError"
    assert fresh_audit.entries[-1]["principal_id"] == "unauthenticated"


@pytest.mark.asyncio
async def test_call_tool_records_audit_entry_even_when_tool_raises() -> None:
    """A tool that raises is still audited, with the error type."""
    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.policy import McpToolPolicy

    server = McpServer(tools=[BrokenTool()], policy=McpToolPolicy(), audit=McpAuditLog())

    with pytest.raises(NotImplementedError):
        await server.call_tool("broken", context=reader_context("tenant-1"))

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
    """A registry built with the shared defaults applies the shared policy and audits."""
    import harborrag_mcp_server.server.server as server_module
    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.policy import McpToolPolicy

    strict_policy = McpToolPolicy(max_results=0)
    fresh_audit = McpAuditLog()
    monkeypatch.setattr(server_module, "_default_policy", strict_policy)
    monkeypatch.setattr(server_module, "_default_audit_log", fresh_audit)
    reader = tenant_reader("demo")
    server = McpServer(access=reader.service)

    with pytest.raises(ValueError, match="MCP result budget exceeded"):
        await server.call_tool(
            "vector_search",
            {"query": "harbor", "tenant_id": "demo"},
            caller=await reader_callers(reader)(),
        )

    assert fresh_audit.entries[-1]["outcome"] == "error"
    assert fresh_audit.entries[-1]["error_type"] == "ValueError"


@pytest.mark.acl
@pytest.mark.asyncio
async def test_tool_calls_need_a_key_token(monkeypatch) -> None:
    """Only a verified HarborRAG key runs a tool; the owner, a guest and no token do not.

    Kills: a role claim or the owner token accepted as a caller.
    """
    from types import SimpleNamespace

    dependencies = pytest.importorskip("fastmcp.server.dependencies")

    from fastmcp.exceptions import ToolError
    from fastmcp.server.auth import AccessToken

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler
    from harborrag_mcp_server.server.callers import request_caller

    owner = AccessToken(
        token="",
        client_id="harborrag-local",
        scopes=["mcp:read", "mcp:admin"],
        claims={"sub": "harborrag-local", "role": "owner", "tenants": ["*"]},
    )
    guest = SimpleNamespace(claims={"sub": "guest-1", "role": "guest"}, client_id="client")
    server = McpServer(audit=McpAuditLog())
    handler = _tool_handler(server, "whoami", request_caller)

    texts = []
    for token in (owner, guest, None):
        monkeypatch.setattr(dependencies, "get_access_token", lambda token=token: token)
        with pytest.raises(ToolError) as raised:
            await handler()
        texts.append(str(raised.value))

    assert texts == ["unauthenticated: invalid API key"] * 3
    assert {entry["principal_id"] for entry in server.audit.entries} == {"unauthenticated"}


@pytest.mark.acl
def test_administration_needs_the_admin_scope() -> None:
    """Only a token with the admin scope administers the server, whatever tenants it names.

    Kills: administration granted by a claim over every tenant instead of the admin scope.
    """
    from types import SimpleNamespace

    from harborrag_mcp_server.server.http_auth import (
        ADMIN_SCOPE,
        READ_SCOPE,
        Unauthorized,
        authorize_administration,
    )

    owner = SimpleNamespace(
        state=SimpleNamespace(token_scopes=frozenset({READ_SCOPE, ADMIN_SCOPE}))
    )
    authorize_administration(owner)

    for scopes in (frozenset({READ_SCOPE}), frozenset()):
        every_tenant = SimpleNamespace(
            state=SimpleNamespace(allowed_tenants=frozenset({"*"}), token_scopes=scopes)
        )
        with pytest.raises(Unauthorized, match="administer"):
            authorize_administration(every_tenant)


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


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_refused_request_is_audited_before_it_is_rejected() -> None:
    """A key probing another tenant is exactly what the trail exists to show.

    The test uses the tenant-scoped ``list_sources``, because ``whoami`` declares no
    tenant and cannot express this refusal. The refusal arrives as a
    ToolError so the masked transport still names it.

    Kills: a refusal raised before the trail records it.
    """
    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    access = canary_access()
    server = McpServer(audit=McpAuditLog(), access=access.service)
    handler = _tool_handler(server, "list_sources", _key_callers(access, "hr.user"))

    with pytest.raises(ToolError, match="not_found: not found"):
        await handler(tenant_id=TENANT_B)

    entries = server.audit.entries
    assert [entry["event"] for entry in entries] == [
        "tool_invocation_attempted",
        "tool_invocation_completed",
    ]
    assert entries[-1]["error_type"] == "HarborNotFoundError"
    assert entries[-1]["outcome"] == "error"
    principal = f"user:{access.store.user_id('hr.user')}"
    assert all(entry["principal_id"] == principal for entry in entries)


@pytest.mark.acl
@pytest.mark.asyncio
async def test_whoami_needs_no_tenant_on_the_default_transports() -> None:
    """The data-free tool that declares no tenant must not be refused for lacking one.

    The schema of ``whoami`` forbids a ``tenant_id``, so a client could not supply one
    even to work around a demand for it. A caller over its own tenant and a caller over
    every tenant, who must name a tenant for data, both get their summary through the
    transport's handler.

    Kills: ``whoami`` put behind the access check, which refuses a caller over every
    tenant for naming none.
    """
    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    own = tenant_reader("demo")
    every = tenant_reader("demo", "finance")

    for reader in (own, every):
        server = McpServer(audit=McpAuditLog(), access=reader.service)
        handler = _tool_handler(server, "whoami", reader_callers(reader))
        assert (await handler())["tenant_id"] == "demo"


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_tenant_free_tool_still_refuses_a_call_without_a_caller() -> None:
    """Skipping the access check must not skip resolving the caller.

    Kills: a data-free tool that runs for a transport with no caller source.
    """
    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    server = McpServer(audit=McpAuditLog())
    handler = _tool_handler(server, "whoami", None)

    with pytest.raises(ToolError, match="unauthenticated: invalid API key"):
        await handler()

    assert server.audit.entries[-1]["error_type"] == "HarborAuthError"
    assert server.audit.entries[-1]["principal_id"] == "unauthenticated"


@pytest.mark.asyncio
async def test_the_audit_records_which_tenant_a_call_touched() -> None:
    """The first question asked of a trail, and it could not answer it.

    The ``vector_search`` call is rejected for its missing query; the point is
    that the attempt is recorded against the tenant it aimed at. ``whoami`` takes no
    tenant, and ``vector_search`` records the tenant that drove policy and validation.
    """
    from harborrag_mcp_server.audit import McpAuditLog

    log = McpAuditLog()
    reader = tenant_reader("ACME")
    server = McpServer(audit=log, access=reader.service)
    caller = await reader_callers(reader)()

    await server.call_tool("whoami", {}, caller=caller)
    with contextlib.suppress(Exception):
        await server.call_tool("vector_search", {"tenant_id": "ACME"}, caller=caller)

    tenants = [entry["tenant_id"] for entry in log.entries]
    assert tenants[0] is None
    assert "ACME" in tenants


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_refused_cross_tenant_call_is_audited_under_the_tenant_it_asked_for() -> None:
    """Both audit lines of a refused call name the tenant that was asked for.

    Mutant killed: a refusal audited without a tenant, so the trail does not show which
    tenant a key probed.
    """
    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog
    from harborrag_mcp_server.server import _tool_handler

    access = canary_access()
    server = McpServer(audit=McpAuditLog(), access=access.service)
    handler = _tool_handler(server, "vector_search", _key_callers(access, "hr.user"))

    with pytest.raises(ToolError, match="not_found: not found"):
        await handler(tenant_id=TENANT_B, query="harbor")

    assert [entry["tenant_id"] for entry in server.audit.entries] == [TENANT_B, TENANT_B]
    assert server.audit.entries[-1]["error_type"] == "HarborNotFoundError"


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
    """An absolute audit path is kept as given."""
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
        """Raise the requested internal error with a secret in its message."""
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
    reader = tenant_reader("demo", "blocked")
    registry = McpServer(tools=[FailingProbe()], audit=McpAuditLog(), access=reader.service)
    registry.configuration = McpConfigurationStore.load(
        path=config_path, specs=registry.list_tools(), audit=registry.audit, environment={}
    )
    transport = create_mcp_server(
        registry=registry, callers=reader_callers(reader), allow_unauthenticated_local=True
    )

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
        """Report a failure with the ``no_indexed_content`` code."""
        return {
            "ok": False,
            "error": "No content has been ingested yet, so there is nothing to search",
            "error_code": "no_indexed_content",
        }


@pytest.mark.asyncio
async def test_a_reported_tool_failure_reaches_the_client_with_its_error_code() -> None:
    """A reported failure reaches the client as ``<error_code>: <error>``."""
    import fastmcp
    from fastmcp.exceptions import ToolError

    from harborrag_mcp_server.audit import McpAuditLog

    reader = tenant_reader("demo")
    registry = McpServer(
        tools=[ReportingFailureProbe()], audit=McpAuditLog(), access=reader.service
    )
    transport = create_mcp_server(
        registry=registry, callers=reader_callers(reader), allow_unauthenticated_local=True
    )

    async with fastmcp.Client(transport) as client:
        with pytest.raises(ToolError) as raised:
            await client.call_tool("reporting_failure_probe", {"tenant_id": "demo"})

    assert str(raised.value) == (
        "no_indexed_content: No content has been ingested yet, so there is nothing to search"
    )


@pytest.mark.asyncio
async def test_a_tenant_refused_by_the_access_policy_is_reported(tmp_path) -> None:
    """A tenant the access policy refuses reaches the client as a disabled tool."""
    import fastmcp
    from fastmcp.exceptions import ToolError

    from harborrag_engine.tools.dispatcher import ToolInvoker
    from harborrag_mcp_server.audit import McpAuditLog

    class DenyBlocked:
        def allowed(self, context, name):
            return str(context.access.tenant_id) != "blocked"

    reader = tenant_reader("blocked")
    invoker = ToolInvoker([FailingProbe()], access_policy=DenyBlocked())
    registry = McpServer(invoker=invoker, audit=McpAuditLog(), access=reader.service)
    transport = create_mcp_server(
        registry=registry, callers=reader_callers(reader), allow_unauthenticated_local=True
    )

    async with fastmcp.Client(transport) as client:
        with pytest.raises(ToolError, match="failing_probe is disabled"):
            await client.call_tool("failing_probe", {"tenant_id": "blocked"})


def _key_callers(access: CanaryAccess, key_name: str):
    """Return the caller source of one canary key, as stdio resolves its configured key."""
    from pydantic import SecretStr

    from harborrag_mcp_server.server.callers import key_caller

    return key_caller(access.service, SecretStr(access.keys[key_name]))
