"""FastMCP transports for the HarborRAG reader and Explorer servers.

Every tool call runs through one audited handler, for the caller its ``CallerSource``
resolves from a HarborRAG key. The handler records the call's access decision around the
caller's resolution too, so a key refused there is recorded. Only an access refusal, a
refusal the caller can correct and a tool's own reported failure reach the client as
text. Any other exception is masked, and no error leaves a handler with the message of the
one behind it, because FastMCP writes both to its log and its span.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from harborrag_core.contracts.access import access_outcome
from harborrag_core.contracts.errors import HarborAuthError, HarborConfigurationError
from harborrag_core.contracts.tools import ToolSpec
from harborrag_engine.security import Transport, access_decision
from harborrag_engine.security.access_service import INVALID_KEY_MESSAGE
from harborrag_mcp_server.server.access_refusals import refusal_text
from harborrag_mcp_server.server.base import BaseMcpServer, tool_reported_error
from harborrag_mcp_server.server.callers import CallerSource, request_caller
from harborrag_mcp_server.server.failures import masked_failure
from harborrag_mcp_server.server.server import McpServer, is_caller_correctable
from harborrag_runtime.observability.mcp_telemetry import UNKNOWN_TOOL

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.server.auth import AuthProvider

    from harborrag_core.security.grants import CallerAccess
    from harborrag_mcp_server.server.explorer import ToolHandler
    from harborrag_runtime.composition.readers import ReaderApplication

type _Lifespan = Callable[[object], AbstractAsyncContextManager[None]]

_SERVER_INSTRUCTIONS = (
    "Find candidates with vector_search for natural-language questions "
    "(include_content=false returns compact hits). Read and cite with fetch_evidence for "
    "chosen chunk IDs, or get_document_context for an ordered, version-bound window of one "
    "document. Use list_sources when corpus scope is unclear, and whoami to see your "
    "tenant, groups and grants. Every call reads only what your key's grants reach. Cite "
    "only evidence chunks returned with their text. A refused call's error starts with its "
    "code (unauthenticated, not_found, forbidden, tenant_required or unavailable), and only "
    "unavailable is worth retrying unchanged."
)
"""What the reader server tells a client model about its tools, sent once per session."""
_REPORTED_FAILURE_FALLBACK = "tool execution failed"
_TRANSPORT_RELEASE_DELAY_S = 0.25


@dataclass(frozen=True, slots=True)
class _TransportOptions:
    """Options both transport factories share.

    Attributes:
        registry: Registry to serve; a default one is built over ``runtime``.
        runtime: Reader runtime whose invoker backs a default registry.
        auth: Authentication provider for network transports.
        callers: Resolves each call's caller; the request's key when ``auth`` is set.
        allow_unauthenticated_local: Allow no ``auth``, for local stdio only.
        manage_runtime_lifecycle: Start and close ``runtime`` with the server.
    """

    registry: McpServer | None
    runtime: ReaderApplication | None
    auth: AuthProvider | None
    callers: CallerSource | None
    allow_unauthenticated_local: bool
    manage_runtime_lifecycle: bool

    def caller_source(self) -> CallerSource | None:
        """Return ``callers``, or the request's verified key when only ``auth`` is set."""
        if self.callers is not None:
            return self.callers
        return request_caller if self.auth is not None else None


def list_tools() -> list[dict[str, object]]:
    """Describe each reader tool by name, description and input schema."""
    return [
        {"name": s.name, "description": s.description, "input_schema": s.input_schema}
        for s in McpServer().list_tools()
    ]


async def call_tool(
    name: str, arguments: dict[str, object] | None = None, **kwargs: object
) -> dict[str, object]:
    """Call one reader tool in process, with keyword arguments merged into ``arguments``.

    The call carries no caller, so the registry refuses it with ``HarborAuthError``.
    """
    payload = dict(arguments or {})
    payload.update(kwargs)
    return await McpServer().call_tool(name, payload)


def create_mcp_server(  # noqa: PLR0913 - each transport option is independent and keyword-only
    *,
    registry: McpServer | None = None,
    runtime: ReaderApplication | None = None,
    auth: AuthProvider | None = None,
    callers: CallerSource | None = None,
    allow_unauthenticated_local: bool = False,
    manage_runtime_lifecycle: bool = False,
) -> object:
    """Create the FastMCP reader server around the audited in-process registry.

    Tools are registered once, from the global configuration, because FastMCP
    builds its tool table at startup. A tool one tenant disables is still
    listed and is refused at call time with a message naming it. A tool
    disabled globally, or closed under ACL, is not registered. Each call runs
    for the caller ``callers`` resolves; without one, every tool call is
    refused as unauthenticated.

    Args:
        registry: Registry to serve; a default one is built over ``runtime``.
        runtime: Reader runtime whose invoker backs a default registry.
        auth: Authentication provider; required unless local stdio is allowed.
        callers: Resolves each call's caller. Defaults to the request's verified key
            when ``auth`` is set.
        allow_unauthenticated_local: Allow no ``auth``, for local stdio only.
        manage_runtime_lifecycle: Start and close ``runtime`` with the server.

    Returns:
        The FastMCP server, ready to run on a transport.

    Raises:
        RuntimeError: FastMCP is not installed, or ``auth`` is missing.
    """
    try:
        from fastmcp.tools import FunctionTool
        from mcp.types import ToolAnnotations
    except ImportError as exc:
        raise RuntimeError(
            "FastMCP transport is not installed; install harborrag-mcp-server"
        ) from exc

    options = _TransportOptions(
        registry=registry,
        runtime=runtime,
        auth=auth,
        callers=callers,
        allow_unauthenticated_local=allow_unauthenticated_local,
        manage_runtime_lifecycle=manage_runtime_lifecycle,
    )
    transport, facade = _transport("HarborRAG", _SERVER_INSTRUCTIONS, options)
    for spec in facade.list_tools():
        annotations = _mcp_annotations(spec)
        transport.add_tool(
            FunctionTool(
                name=spec.name,
                description=spec.description,
                parameters=spec.input_schema,
                output_schema=spec.output_schema,
                annotations=(ToolAnnotations(**annotations) if annotations is not None else None),
                fn=_tool_handler(facade, spec.name, options.caller_source()),
                return_type=dict,
                run_in_thread=False,
            )
        )
    return transport


def require_explorer_extra() -> None:
    """Fail with one message wherever the optional Explorer extra is missing.

    The reader server never needs ``prefab_ui``. The Explorer factory and the
    ``harborrag-mcp-ui`` entry point both call this, so the check exists once.

    Raises:
        RuntimeError: The ``ui`` extra is not installed.
    """
    import importlib.util

    if importlib.util.find_spec("prefab_ui") is None:
        raise RuntimeError(
            "The Explorer MCP UI server is optional and not installed; "
            "install 'harborrag-mcp-server[ui]' to use harborrag-mcp-ui"
        )


def create_explorer_server(  # noqa: PLR0913 - the reader server's options, keyword-only
    *,
    registry: McpServer | None = None,
    runtime: ReaderApplication | None = None,
    auth: AuthProvider | None = None,
    callers: CallerSource | None = None,
    allow_unauthenticated_local: bool = False,
    manage_runtime_lifecycle: bool = False,
) -> object:
    """Create the separate HarborRAG Explorer MCP UI server.

    It serves only the Explorer MCP App, so the reader server's catalog stays
    the reader tools. The app's backends call the same audited handlers the
    reader server registers, over the same registry, configuration and audit
    trail, for the caller ``callers`` resolves, so the UI can reach nothing a reader
    tool call could not.

    Args:
        registry: Registry to serve; a default one is built over ``runtime``.
        runtime: Reader runtime whose invoker backs a default registry.
        auth: Authentication provider; required unless local stdio is allowed.
        callers: Resolves each call's caller. Defaults to the request's verified key
            when ``auth`` is set.
        allow_unauthenticated_local: Allow no ``auth``, for local stdio only.
        manage_runtime_lifecycle: Start and close ``runtime`` with the server.

    Returns:
        The FastMCP server, ready to run on a transport.

    Raises:
        HarborConfigurationError: The configuration disables every tool the Explorer
            uses.
        RuntimeError: The ``ui`` extra is missing, or ``auth`` is missing.
    """
    require_explorer_extra()
    from harborrag_mcp_server.server.explorer import EXPLORER_INSTRUCTIONS, build_explorer

    options = _TransportOptions(
        registry=registry,
        runtime=runtime,
        auth=auth,
        callers=callers,
        allow_unauthenticated_local=allow_unauthenticated_local,
        manage_runtime_lifecycle=manage_runtime_lifecycle,
    )
    transport, facade = _transport("HarborRAG Explorer", EXPLORER_INSTRUCTIONS, options)
    caller_source = options.caller_source()
    app = build_explorer(
        facade,
        lambda name: _tool_handler(facade, name, caller_source),
        functools.partial(_resolved_caller, caller_source),
    )
    if app is None:
        raise HarborConfigurationError(
            "every reader tool the Explorer uses is disabled in the configuration"
        )
    transport.add_provider(app)
    return transport


def _transport(
    name: str, instructions: str, options: _TransportOptions
) -> tuple[FastMCP[None], McpServer]:
    """Build an authenticated FastMCP server and the registry facade it serves.

    The server masks error details. Otherwise FastMCP would send any exception
    escaping a tool as "Error calling tool 'x': {exc}", such as a driver error
    carrying a connection URL. The HTTP route masks to the exception type too.
    A ToolError raised by the handler is still delivered in full, so a model
    keeps the messages it corrects its next call from.
    """
    if options.auth is None and not options.allow_unauthenticated_local:
        raise RuntimeError(
            "MCP transport requires authentication; "
            "set allow_unauthenticated_local=True only for local stdio"
        )
    try:
        from fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "FastMCP transport is not installed; install harborrag-mcp-server"
        ) from exc

    runtime = options.runtime
    facade = options.registry or McpServer(invoker=runtime.invoker if runtime is not None else None)
    lifespan: _Lifespan | None = None
    if options.manage_runtime_lifecycle:
        if runtime is None:
            raise ValueError("runtime lifecycle management requires a runtime")
        lifespan = _runtime_lifespan(runtime)
    transport: FastMCP[None] = FastMCP(
        name,
        auth=options.auth,
        lifespan=lifespan,
        instructions=instructions,
        mask_error_details=True,
    )
    _refuse_unknown_tools(transport, facade, options.caller_source())
    return transport, facade


def _refuse_unknown_tools(
    transport: FastMCP[None], facade: McpServer, callers: CallerSource | None
) -> None:
    """Count, audit and refuse a call of a tool ``transport`` does not serve.

    FastMCP would refuse it without either, and put the name the caller typed on its span.
    A caller that cannot be resolved is refused as such first, as the playground refuses it.
    """
    from fastmcp.exceptions import NotFoundError, ToolError
    from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

    async def refuse(name: str, arguments: dict[str, Any]) -> None:
        try:
            caller = await _resolved_caller(callers)
        except Exception as exc:
            if access_outcome(exc) is None:
                raise
            await facade.refuse_unresolved_caller(name, arguments, exc)
            raise ToolError(refusal_text(exc)) from None
        await facade.refuse_unknown_tool(name, arguments, caller=caller)

    class UnknownToolMiddleware(Middleware):
        async def on_call_tool(
            self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
        ) -> Any:
            name = context.message.name
            if await _serves(transport, name):
                return await call_next(context)
            try:
                await refuse(name, context.message.arguments or {})
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001 - masked; logged without the message
                raise masked_failure(UNKNOWN_TOOL, exc) from None
            raise NotFoundError("Unknown tool")

    transport.add_middleware(UnknownToolMiddleware())


async def _serves(transport: FastMCP[None], name: str) -> bool:
    """Whether ``transport`` has a tool called ``name``, or one a rendered UI calls by it."""
    from fastmcp.server.providers.addressing import parse_hashed_backend_name

    if await transport.get_tool(name) is not None:
        return True
    hashed = parse_hashed_backend_name(name)
    return hashed is not None and await transport.get_tool_by_hash(*hashed) is not None


def _mcp_annotations(spec: ToolSpec) -> dict[str, Any] | None:
    """Return the spec's own MCP annotations, or derive them from its behaviour."""
    if spec.annotations is not None:
        return spec.annotations
    behavior = spec.behavior
    if behavior is None:
        return None
    return {
        "readOnlyHint": behavior.read_only,
        "destructiveHint": behavior.destructive,
        "idempotentHint": behavior.idempotent,
        "openWorldHint": behavior.open_world,
    }


def _runtime_lifespan(runtime: ReaderApplication) -> _Lifespan:
    """Start the reader runtime with the server and close it on shutdown.

    Ctrl-C cancels the server task while aiobotocore is still closing its
    session, so shutdown lets the close finish before cancelling. aiobotocore
    releases its transport one event-loop turn after ``aclose()``, so the
    lifespan waits a moment before it ends.
    """

    @asynccontextmanager
    async def lifespan(server: object) -> AsyncIterator[None]:
        del server
        try:
            await runtime.start()
            yield
        finally:
            close_task = asyncio.create_task(runtime.aclose())
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                await close_task
                raise
            await asyncio.sleep(_TRANSPORT_RELEASE_DELAY_S)

    return lifespan


def _tool_handler(server: McpServer, tool_name: str, callers: CallerSource | None) -> ToolHandler:
    """Return the audited FastMCP handler that runs one registry tool for its caller.

    ``callers`` resolves the caller: the request's verified key on HTTP, the configured
    key on stdio. A caller that cannot be resolved is audited under the unauthenticated
    principal, counted as a call of the tool, and refused. Every access refusal, one inside
    an exception group included, reaches the client as its outcome and a fixed message,
    never the error's own text. Each call leaves one access decision record, a call
    refused while its caller is resolved included.
    """

    from fastmcp.exceptions import ToolError

    async def invoke(**arguments: object) -> dict[str, object]:
        try:
            result = await _audited_call(server, tool_name, callers, arguments)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - masked; logged without the message
            raise masked_failure(tool_name, exc) from None
        if tool_reported_error(result):
            raise ToolError(_reported_failure_message(result))
        return result

    invoke.__name__ = tool_name
    return invoke


async def _audited_call(
    server: McpServer,
    tool_name: str,
    callers: CallerSource | None,
    arguments: dict[str, object],
) -> dict[str, object]:
    """Run one registry tool for its caller, and give each refusal the text a client gets."""
    from fastmcp.exceptions import ToolError

    async with access_decision(
        server.access_telemetry, transport=Transport.MCP, operation=tool_name
    ):
        try:
            caller = await _resolved_caller(callers)
        except Exception as exc:
            if access_outcome(exc) is None:
                raise
            await server.refuse_unresolved_caller(tool_name, arguments, exc)
            raise ToolError(refusal_text(exc)) from None
        try:
            return await server.call_tool(tool_name, arguments, caller=caller)
        except Exception as exc:
            if access_outcome(exc) is not None:
                raise ToolError(refusal_text(exc)) from None
            if is_caller_correctable(exc):
                raise _caller_error(exc) from None
            raise


async def _resolved_caller(callers: CallerSource | None) -> CallerAccess:
    """Return the caller ``callers`` resolves; with no source, the call is unauthenticated."""
    if callers is None:
        raise HarborAuthError(INVALID_KEY_MESSAGE)
    return await callers()


def _reported_failure_message(result: dict[str, object]) -> str:
    """Return a tool's own failure message, led by its ``error_code`` when it has one.

    A ToolError reaches an MCP client as text only, so the code that tells the
    client whose problem the failure is travels at the start of the message.
    """
    message = result.get("error")
    text = message if isinstance(message, str) else _REPORTED_FAILURE_FALLBACK
    code = result.get("error_code")
    return f"{code}: {text}" if isinstance(code, str) and code else text


def _caller_error(exc: Exception) -> Exception:
    """Deliver a caller-correctable refusal in full through the masked transport.

    ``mask_error_details`` reduces any other exception to "Error calling tool
    'x'". Schema and argument-budget violations, an invalid tenant argument, and an
    unknown or disabled tool are the messages a model corrects its next call from.
    Only the refusals ``call_tool`` marks before the tool runs qualify, so an error
    from the tool's own execution stays masked whatever its type. The audit trail
    has already recorded the original type.
    """
    from fastmcp.exceptions import ToolError

    return ToolError(str(exc))


__all__ = [
    "BaseMcpServer",
    "McpServer",
    "call_tool",
    "create_explorer_server",
    "create_mcp_server",
    "require_explorer_extra",
    "list_tools",
]
