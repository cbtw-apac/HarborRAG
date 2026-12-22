"""HarborRAG Explorer: an MCP App for searching the corpus through the reader tools.

MCP Apps let a tool answer with an interactive UI that the host renders in a
sandboxed frame (Claude, ChatGPT, VS Code, the MCP Inspector ``Apps`` tab).
FastMCP describes that UI with Prefab components: the entry tool returns a
``PrefabApp`` and the UI calls backend tools through ``CallTool``.

The explorer is served by its own MCP server (``harborrag-mcp-ui``), so the
reader server's catalog stays the reader tools. It adds no data path of
its own: every backend delegates to the same audited handler the reader tools
are registered with, so a search from the UI runs for the caller of the presented
key and is access-checked, policy-checked, schema-validated and audited like a
``vector_search`` call from a model. A call that names no tenant runs in the
caller's own tenant, and a caller over every tenant must name one, as on ``/mcp``.
A host that lets the model call a backend directly reaches that same boundary,
nothing wider. A call the Explorer refuses before a reader tool runs is counted, audited
and recorded as ``/mcp`` does it, and no value the caller sent reaches a span or a log.

The module has no ``from __future__ import annotations``: FastMCP builds each tool
schema from the handler's evaluated signature, and the handlers annotate with names
that only exist inside ``build_explorer``.
"""

import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from pydantic import TypeAdapter, ValidationError

from harborrag_core.contracts.access import access_outcome
from harborrag_core.contracts.errors import HarborValidationError, TenantRequiredError
from harborrag_engine.security import Transport, access_decision, name_operation, note_caller
from harborrag_engine.security.access_admin_reach import any_all_grant
from harborrag_engine.tools.access_arguments import named_tenant
from harborrag_mcp_server.server.access_refusals import refusal_text
from harborrag_mcp_server.server.explorer import views
from harborrag_mcp_server.server.explorer.ui import ExplorerLayout, explorer_view, opening_tab
from harborrag_mcp_server.server.failures import masked_failure
from harborrag_mcp_server.server.server import UNAUTHENTICATED_PRINCIPAL

if TYPE_CHECKING:
    from fastmcp import FastMCPApp
    from fastmcp.server.transforms import Transform

    from harborrag_core.contracts.tools import ToolSpec
    from harborrag_core.security.grants import CallerAccess
    from harborrag_mcp_server.server.callers import CallerSource
    from harborrag_mcp_server.server.server import McpServer

type ToolHandler = Callable[..., Awaitable[dict[str, object]]]
type SearchMode = Literal["evidence"]
"""The search modes a client may choose. Entity search stays out while its tool is closed."""
type SearchLane = Literal["hybrid", "dense", "sparse"]
type BrowseKind = Literal["sources"]
"""The listings a client may choose. The document listing stays out while its tool is closed."""
type GraphAction = Literal["resolve", "expand"]
type SelectorKind = Literal["exact_title", "provider_id", "node_key"]

_sent_arguments: ContextVar[Mapping[str, object]] = ContextVar("harborrag_explorer_arguments")
"""The arguments of the Explorer call being served, as the client sent them.

A refusal audits their hash, wherever in the call it is made.
"""
EXPLORER_APP_NAME = "HarborRAG Explorer"
EXPLORER_ENTRY_TOOL = "open_explorer"
EXPLORER_INSTRUCTIONS = (
    "Call open_explorer when the user wants to search or read the HarborRAG corpus "
    "themselves. It shows them an interactive UI; evidence they choose comes back as a "
    "chat message citing evidence IDs."
)

_BACKENDS: dict[str, dict[str, str]] = {
    "explorer_search": {"evidence": "vector_search", "entities": "find_entities"},
    "explorer_read": {"evidence": "fetch_evidence", "document": "get_document_context"},
    "explorer_browse": {"documents": "list_documents", "sources": "list_sources"},
    "explorer_graph": {"resolve": "resolve_graph_nodes", "expand": "graph_subgraph_search"},
}
"""The modes of each backend and the reader tool each mode calls.

A mode exists only while its reader tool is enabled, and a backend only while it has a
mode.
"""
_LIMIT_FIELDS = {
    "vector_search": ("top_k", 20),
    "find_entities": ("limit", 20),
    "get_document_context": ("limit", 10),
}
_EVIDENCE_WINDOW = 5
_EMPTY_READER: dict[str, Any] = {
    "kind": "",
    "title": "",
    "section": "",
    "text": "",
    "evidence_id": "",
    "document_id": "",
    "document_version_id": "",
    "connector_type": "",
    "chunks": [],
    "outline": [],
    "next_cursor": "",
    "summary": "",
    "chat_message": "",
    "context_message": "",
}


def _modes_for(enabled: set[str]) -> dict[str, dict[str, str]]:
    return {
        backend: {mode: reader for mode, reader in modes.items() if reader in enabled}
        for backend, modes in _BACKENDS.items()
    }


def _tool_names_for(modes: dict[str, dict[str, str]]) -> list[str]:
    backends = [name for name, backend_modes in modes.items() if backend_modes]
    return [*backends, EXPLORER_ENTRY_TOOL] if backends else []


def explorer_modes(registry: "McpServer") -> dict[str, dict[str, str]]:
    """Return the enabled modes of every backend, each mapped to the reader tool it calls."""
    return _modes_for({spec.name for spec in registry.list_tools()})


def explorer_tool_names(registry: "McpServer") -> list[str]:
    """Return the tool names the explorer registers for this registry, in order."""
    return _tool_names_for(explorer_modes(registry))


def build_explorer(  # noqa: C901 - one closure per backend shares the registry state
    registry: "McpServer",
    handler: Callable[[str], ToolHandler],
    callers: "CallerSource",
) -> "FastMCPApp | None":
    """Build the explorer app, or ``None`` when every tool it needs is disabled.

    The registry's tool list is read once, and every mode, name, limit and catalog
    entry comes from it. The global result ceilings size the UI's ``top_k`` control
    only. Every call clamps to its tenant's own ceiling, which the tenant's limit
    overrides may narrow. Each backend function is named after the tool it registers
    as, because a Prefab ``CallTool`` reference resolves by the function's ``__name__``.

    Args:
        registry: The registry whose reader tools the backends call.
        handler: Builds the audited transport handler for a reader tool name. It is
            passed in rather than imported so this package stays independent of the
            transport factory that owns it.
        callers: Resolves the caller of the current call. A call that names no tenant
            runs in the caller's own tenant. One whose caller cannot be resolved, or
            whose caller reaches every tenant, is counted, audited, recorded and refused.

    Returns:
        The Explorer app, or ``None`` when no backend has an enabled mode.
    """
    from fastmcp import FastMCPApp
    from fastmcp.exceptions import ToolError
    from mcp.types import ToolAnnotations
    from prefab_ui.app import PrefabApp

    specs = registry.list_tools()
    enabled = {spec.name for spec in specs}
    modes = _modes_for(enabled)
    names = _tool_names_for(modes)
    if not names:
        return None
    limits = {
        tool: _schema_maximum(specs, tool, name, default=default)
        for tool, (name, default) in _LIMIT_FIELDS.items()
    }
    app = FastMCPApp(EXPLORER_APP_NAME)

    def reader_for(backend: str, mode: str) -> str:
        reader = modes[backend].get(mode)
        if reader is None:
            raise _RefusedRequest(f"{mode} is not enabled on this server.")
        return reader

    async def tenant_for(tenant_id: str, tool: str) -> str:
        """Return the call's tenant, or refuse the call as ``/mcp`` refuses it."""
        return await _call_tenant(registry, callers, tenant_id, tool)

    async def explorer_search(
        query: str,
        tenant_id: str = "",
        mode: SearchMode = "evidence",
        top_k: int = 5,
        lane: SearchLane = "hybrid",
    ) -> dict[str, Any]:
        """Search the tenant corpus for the explorer UI."""
        text = query.strip()
        if not text:
            raise _RefusedRequest("Enter a question or keywords to search.")
        reader = reader_for("explorer_search", mode)
        tenant = await tenant_for(tenant_id, "explorer_search")
        size = max(1, min(int(top_k), _tenant_maximum(registry, tenant, reader)))
        if reader == "find_entities":
            result = await handler(reader)(query=text, tenant_id=tenant, limit=size)
            rows = views.entity_rows(result)
            message = views.entity_chat_message(text, rows)
            return _SearchState(
                "entities", mode, text, tenant, entities=rows, chat_message=message
            ).as_dict()
        result = await handler(reader)(query=text, tenant_id=tenant, top_k=size, lane=lane)
        hits = views.search_hits(result)
        message = views.search_chat_message(text, hits, "search")
        return _SearchState(
            "evidence", mode, text, tenant, hits=hits, chat_message=message
        ).as_dict()

    async def explorer_read(
        tenant_id: str = "",
        evidence_id: str = "",
        document_id: str = "",
        cursor: str = "",
    ) -> dict[str, Any]:
        """Open one evidence chunk with its reading window, or a window of a document.

        A document's context window carries its title, so the reader view needs no
        second, separately audited metadata call.
        """
        tenant = await tenant_for(tenant_id, "explorer_read")
        chunk_id, document = evidence_id.strip(), document_id.strip()
        if chunk_id:
            reader = reader_for("explorer_read", "evidence")
            request: dict[str, str] = {"chunk_id": chunk_id}
            if document:
                request["expected_document_id"] = document
            fetched = await handler(reader)(tenant_id=tenant, items=[request])
            items = fetched.get("items")
            item = items[0] if isinstance(items, list) and items else None
            if not isinstance(item, Mapping) or item.get("availability") != "available":
                raise ToolError(
                    "This evidence is unavailable: it may be unpublished, replaced, "
                    "or outside your access."
                )
            return views.evidence_reader(item, await evidence_window(tenant, item))
        if not document:
            raise _RefusedRequest("Choose a search hit, an entity or a document to read.")
        reader = reader_for("explorer_read", "document")
        arguments: dict[str, Any] = {
            "tenant_id": tenant,
            "document_id": document,
            "limit": _tenant_maximum(registry, tenant, reader),
        }
        if cursor.strip():
            arguments["cursor"] = cursor.strip()
        else:
            arguments["include_outline"] = True
        return views.document_reader(await handler(reader)(**arguments))

    async def evidence_window(
        tenant: str, item: Mapping[str, object]
    ) -> Mapping[str, object] | None:
        """The chunks around a fetched evidence item; optional, so failures are dropped."""
        document = item.get("document_id")
        if "get_document_context" not in enabled or not isinstance(document, str):
            return None
        arguments: dict[str, Any] = {
            "tenant_id": tenant,
            "document_id": document,
            "anchor_chunk_id": item.get("chunk_id"),
            "limit": min(
                _EVIDENCE_WINDOW, _tenant_maximum(registry, tenant, "get_document_context")
            ),
        }
        version = item.get("document_version_id")
        if isinstance(version, str) and version:
            arguments["expected_document_version_id"] = version
        try:
            return await handler("get_document_context")(**arguments)
        except Exception:  # noqa: BLE001 - the window is optional; the evidence still shows
            return None

    async def explorer_browse(
        tenant_id: str = "",
        kind: BrowseKind = "sources",
        cursor: str = "",
    ) -> dict[str, Any]:
        """Page through the sources of the tenant that the caller may read."""
        reader = reader_for("explorer_browse", kind)
        arguments: dict[str, Any] = {"tenant_id": await tenant_for(tenant_id, "explorer_browse")}
        if cursor.strip():
            arguments["cursor"] = cursor.strip()
        return views.browse_rows(kind, await handler(reader)(**arguments))

    async def explorer_graph(
        tenant_id: str = "",
        action: GraphAction = "resolve",
        value: str = "",
        selector_kind: SelectorKind = "exact_title",
    ) -> dict[str, Any]:
        """Resolve a graph node, or expand the neighborhood around one."""
        text = value.strip()
        if not text:
            raise _RefusedRequest("Enter a title, a provider ID or a node key.")
        reader = reader_for("explorer_graph", action)
        tenant = await tenant_for(tenant_id, "explorer_graph")
        if action == "resolve":
            result = await handler(reader)(
                tenant_id=tenant, selector={"kind": selector_kind, "value": text}
            )
            return views.candidate_rows(result)
        return views.neighborhood(text, await handler(reader)(tenant_id=tenant, start_node=text))

    backends: dict[str, ToolHandler] = {}
    for function in (explorer_search, explorer_read, explorer_browse, explorer_graph):
        if function.__name__ in names:
            app.tool(timeout=120)(function)
            backends[function.__name__] = function

    search_modes = list(modes["explorer_search"])
    layout = ExplorerLayout(
        search=backends.get("explorer_search"),
        read=backends.get("explorer_read"),
        browse=backends.get("explorer_browse"),
        graph=backends.get("explorer_graph"),
        search_modes=search_modes,
        browse_kinds=list(modes["explorer_browse"]),
        graph_actions=list(modes["explorer_graph"]),
        top_k_limit=max(
            (limits[_BACKENDS["explorer_search"][mode]] for mode in search_modes), default=20
        ),
        catalog=[
            {
                "name": spec.name,
                "capability": spec.capability,
                "description": _first_sentence(spec.description),
            }
            for spec in specs
        ],
    )
    search = backends.get("explorer_search")

    @app.ui(
        name=EXPLORER_ENTRY_TOOL,
        title="HarborRAG Explorer",
        description=(
            "Open the interactive HarborRAG Explorer for the user: search evidence, read "
            "evidence in its document, and browse the sources their key may read. Call it "
            "when the user wants to explore the corpus themselves; it returns a UI, not "
            "citable evidence. Pass query to open with that search already run."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        timeout=120,
    )
    async def open_explorer(
        query: str = "",
        tenant_id: str = "",
        mode: SearchMode = "evidence",
    ) -> PrefabApp:
        tenant = await tenant_for(tenant_id, EXPLORER_ENTRY_TOOL)
        start_mode = mode if mode in search_modes else (search_modes[0] if search_modes else "")
        initial = _SearchState(start_mode, start_mode, "", tenant).as_dict()
        error = ""
        if query.strip() and search is not None:
            try:
                initial = await search(query, tenant_id=tenant, mode=start_mode)
            except ToolError as exc:
                error = str(exc)
        empty_page = {"rows": [], "next_cursor": "", "summary": "Not loaded yet."}
        return PrefabApp(
            title="HarborRAG Explorer",
            view=explorer_view(layout, tenant=tenant, query=query, mode=start_mode),
            state={
                "tenant_id": tenant,
                "query": query,
                "mode": start_mode,
                "top_k": 5,
                "lane": "hybrid",
                "tab": opening_tab(layout),
                "search": initial,
                "reader": dict(_EMPTY_READER),
                "documents": dict(empty_page),
                "sources": dict(empty_page),
                "graph": {"candidates": [], "summary": ""},
                "graph_kind": "exact_title",
                "graph_value": "",
                "neighborhood": {"nodes": [], "relations": [], "chart": "", "summary": ""},
                "error": error,
            },
        )

    app.add_transform(
        _checked_calls(registry, callers, {**backends, EXPLORER_ENTRY_TOOL: open_explorer})
    )
    return app


class _RefusedRequest(Exception):
    """An Explorer call the caller has to correct; the message holds no value it sent."""


def _checked_calls(
    registry: "McpServer", callers: "CallerSource", functions: Mapping[str, Callable[..., Any]]
) -> "Transform":
    """Return the transform that checks each Explorer call's arguments before FastMCP does.

    FastMCP refuses an argument that breaks a tool's signature before the tool runs, and
    writes the value the caller sent to the call's span. The transform hands each tool its
    arguments unchecked, checks them against the same signature, and refuses a bad one as
    ``_refuse_request`` does. The schema each tool lists is unchanged.

    Args:
        registry: The registry that counts and audits the refusals.
        callers: Resolves the caller of the current call.
        functions: The Explorer's functions by the tool name each is registered under.

    Returns:
        The transform to add to the Explorer app.
    """
    from fastmcp.server.transforms import GetToolNext, Transform
    from fastmcp.tools import FunctionTool, Tool
    from fastmcp.utilities.versions import VersionSpec

    checked = {
        name: _checked(registry, callers, name, function) for name, function in functions.items()
    }

    class CheckedCalls(Transform):
        async def get_tool(
            self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
        ) -> Tool | None:
            tool = await call_next(name, version=version)
            if not isinstance(tool, FunctionTool):
                return tool
            return tool.model_copy(update={"fn": checked[tool.name]})

    return CheckedCalls()


def _checked(
    registry: "McpServer", callers: "CallerSource", tool: str, function: Callable[..., Any]
) -> Callable[..., Awaitable[Any]]:
    """Wrap an Explorer function so a refused request leaves a trail and a failure is masked."""
    from fastmcp.exceptions import ToolError

    signature: TypeAdapter[Any] = TypeAdapter(function)
    declared = list(inspect.signature(function).parameters)

    async def run(arguments: dict[str, object]) -> Any:
        try:
            try:
                call = signature.validate_python(arguments)
            except ValidationError as exc:
                raise _RefusedRequest(_argument_fault(exc, declared)) from None
            return await call
        except _RefusedRequest as refusal:
            await _refuse_request(registry, callers, tool, HarborValidationError(str(refusal)))

    async def invoke(**arguments: object) -> Any:
        sent = _sent_arguments.set(arguments)
        try:
            return await run(arguments)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - masked; logged without the message
            raise masked_failure(tool, exc) from None
        finally:
            _sent_arguments.reset(sent)

    return invoke


def _argument_fault(error: ValidationError, declared: Sequence[str]) -> str:
    """Name the first argument that failed and what it must be, never what the caller sent.

    A name that is not declared is the caller's own text, so the declared ones are listed
    in its place.
    """
    [first, *_] = error.errors(include_url=False, include_context=False, include_input=False)
    argument = first["loc"][0] if first["loc"] else None
    if argument not in declared:
        return f"arguments: allows only {json.dumps(list(declared), separators=(',', ':'))}"
    return f"arguments.{argument}: {first['msg']}"


@dataclass(frozen=True)
class _SearchState:
    """One search as the UI state shows it.

    Attributes:
        kind: Which result list the search fills, ``evidence`` or ``entities``.
        mode: The search mode the client chose.
        query: The query, or an empty string before the first search.
        tenant: The tenant the search ran in.
        hits: The evidence hits.
        entities: The entity rows.
        chat_message: The message that cites the results in the chat.
    """

    kind: str
    mode: str
    query: str
    tenant: str
    hits: list[dict[str, Any]] = field(default_factory=list)
    entities: list[dict[str, Any]] = field(default_factory=list)
    chat_message: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Return the state the UI binds, with its count and summary."""
        count = len(self.entities) if self.kind == "entities" else len(self.hits)
        label = views.SEARCH_LABELS.get(self.mode, self.mode)
        return {
            "kind": self.kind,
            "mode": self.mode,
            "query": self.query,
            "tenant_id": self.tenant,
            "hits": self.hits,
            "entities": self.entities,
            "count": count,
            "summary": f"{count} {label} result(s) for tenant {self.tenant}" if self.query else "",
            "chat_message": self.chat_message,
        }


async def _call_tenant(
    registry: "McpServer", callers: "CallerSource", tenant_id: str, tool: str
) -> str:
    """Return the tenant of one Explorer call, or refuse the call as ``/mcp`` would.

    A well-formed typed tenant is returned, and the reader tool's access check decides
    whether the caller reaches it. With none, the caller is resolved and its own tenant
    returned, unless its grants reach every tenant, as on ``/mcp``. An access refusal is
    counted, audited and left as the call's access decision record, under the caller when
    one was resolved. A call that goes on leaves no record here, because its reader tool
    leaves one, and an error that is no refusal propagates with no record.

    Args:
        registry: The registry that counts and audits the refusal.
        callers: Resolves the caller of the current call.
        tenant_id: The tenant the call names, or an empty string.
        tool: The Explorer tool called, which names the refusal.

    Returns:
        The tenant the call runs in.

    Raises:
        _RefusedRequest: The typed tenant is malformed. The text says how.
        ToolError: The caller could not be resolved, its permissions could not be read,
            or it reaches every tenant and the call names none. The text is the refusal's
            outcome and fixed message.
    """
    if tenant_id:
        try:
            typed = named_tenant({"tenant_id": tenant_id})
        except HarborValidationError as exc:
            raise _RefusedRequest(str(exc)) from None
        if typed is not None:
            return typed
    async with access_decision(registry.access_telemetry, transport=Transport.MCP):
        access = await _caller_or_refused(registry, callers, tool)
        if any_all_grant(access.grants):
            note_caller(access)
            refusal = TenantRequiredError("tenant_id is required")
            await _refuse(registry, tool, refusal, access.caller.principal_id)
        return str(access.caller.tenant_id)


async def _refuse_request(
    registry: "McpServer", callers: "CallerSource", tool: str, refusal: HarborValidationError
) -> NoReturn:
    """Refuse a call whose arguments the caller has to correct, as ``/mcp`` would.

    The caller is resolved first, so a key that cannot be is refused for that instead, and
    the refusal is counted, audited and recorded as an invalid request under the caller.

    Args:
        registry: The registry that counts and audits the refusal.
        callers: Resolves the caller of the current call.
        tool: The Explorer tool called.
        refusal: What the caller has to correct.

    Raises:
        ToolError: Always, with the text of the refusal the call ended in.
    """
    async with access_decision(registry.access_telemetry, transport=Transport.MCP):
        access = await _caller_or_refused(registry, callers, tool)
        note_caller(access)
        await _refuse(registry, tool, refusal, access.caller.principal_id)


async def _caller_or_refused(
    registry: "McpServer", callers: "CallerSource", tool: str
) -> "CallerAccess":
    """Return the current call's caller, or refuse the call as one nobody stands behind."""
    try:
        return await callers()
    except Exception as exc:
        if access_outcome(exc) is None:
            raise
        await _refuse(registry, tool, exc, UNAUTHENTICATED_PRINCIPAL)


async def _refuse(
    registry: "McpServer", tool: str, error: Exception, principal_id: str
) -> NoReturn:
    """Name the decision record after ``tool``, count and audit ``error``, and raise it.

    The audit keeps a hash of what the client sent, as for a call of a reader tool.

    Args:
        registry: The registry that counts and audits the refusal.
        tool: The Explorer tool called.
        error: The access refusal, or the request the caller has to correct.
        principal_id: Who called, or the unauthenticated principal.

    Raises:
        ToolError: Always, with the access refusal's outcome and fixed message, or with
            what the caller has to correct.
    """
    from fastmcp.exceptions import ToolError

    name_operation(tool)
    await registry.refuse_before_tool(tool, _sent_arguments.get(), error, principal_id=principal_id)
    text = str(error) if access_outcome(error) is None else refusal_text(error)
    raise ToolError(text) from None


def _first_sentence(description: str) -> str:
    head, separator, _ = description.partition(". ")
    return head + "." if separator else description


def _tenant_maximum(registry: "McpServer", tenant: str, tool: str) -> int:
    """The result ceiling ``tool`` validates a call from ``tenant`` against.

    Resolved per call, not once at build time: a tenant's ``limits`` override
    narrows its schema below the global maximum, and a request sized to the
    global one fails that tenant's schema validation.
    """
    name, default = _LIMIT_FIELDS[tool]
    spec = next((item.spec for item in registry.tools or () if item.spec.name == tool), None)
    if spec is not None and registry.configuration is not None:
        spec = registry.configuration.tool_spec(spec, tenant)
    return _schema_maximum([spec] if spec is not None else [], tool, name, default=default)


def _schema_maximum(specs: "Sequence[ToolSpec]", tool: str, field: str, *, default: int) -> int:
    spec = next((item for item in specs if item.name == tool), None)
    properties = spec.input_schema.get("properties") if spec is not None else None
    bound = properties.get(field, {}).get("maximum") if isinstance(properties, dict) else None
    return bound if isinstance(bound, int) and bound > 0 else default


__all__ = [
    "EXPLORER_APP_NAME",
    "EXPLORER_ENTRY_TOOL",
    "EXPLORER_INSTRUCTIONS",
    "build_explorer",
    "explorer_modes",
    "explorer_tool_names",
]
