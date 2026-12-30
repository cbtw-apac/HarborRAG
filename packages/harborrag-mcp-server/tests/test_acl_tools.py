"""MCP serves read tools only, closes the tools that cannot filter, and narrows searches.

The graph, entity and document-listing tools cannot yet filter by the caller's grants.
The catalog still builds them, so configuration files that name them keep loading, but
the registry leaves them out of every listing and refuses a call to one exactly as it
refuses a tool name it does not know.

``vector_search`` searches only the projects and sources a call names. A named item
outside the grants answers exactly as a missing one, a malformed list is the caller's to
correct, and the configuration cannot set a default for either list.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from acl_support import (
    BASE_URL,
    RECORDING_PROBE,
    CanaryAccess,
    RecordingRetrieval,
    RecordingTool,
    canary_access,
    mcp_client,
    served_app,
)
from catalog_support import CATALOG_TOOLS, EXPECTED_READER_TOOLS
from fastmcp import Client
from fastmcp.exceptions import ToolError
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from harborrag_core.contracts.errors import GraphSearchClosedError
from harborrag_core.contracts.tools import ToolSpec
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.canary_corpus import PROJECT_A, TENANT_A, TENANT_B, canary_source_id
from harborrag_core.security.context import AccessScope, ScopeCoverage
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.testing.retrieval_fakes import RecordingStore
from harborrag_engine.tools import catalog
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.dispatcher import ToolInvoker
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_mcp_server.__main__ import _PACKAGED_CONFIG_PATH, _tool_names
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfiguration, McpConfigurationStore
from harborrag_mcp_server.server import _SERVER_INSTRUCTIONS, McpServer
from harborrag_runtime.observability.mcp_telemetry import McpTelemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CLOSED_TOOLS = [
    "describe_graph",
    "graph_triplet_search",
    "graph_subgraph_search",
    "graph_path_search",
    "resolve_graph_nodes",
    "find_entities",
    "list_documents",
]
"""The tools closed under ACL until their reads filter by the caller's grants."""
CLOSED_PROMISES = ["local_semantic", "observe_graph", "source-entity cards"]
"""The closed mode, the closed argument and the entity filter's old promise."""
UNKNOWN_TOOL = "no_such_tool"
CALL_ROUTE = "/api/tools/call"
CATALOG_ROUTE = "/api/tools"
HEALTH_ROUTE = "/healthz"
TOOL_CALLS = "harborrag.mcp.tool.calls"
SCHEMA_REFUSAL = "arguments do not match the tool schema"
READER_KEY = "hr.user"
ENGINEER_KEY = "eng.user"
NOT_FOUND_TEXT = "not_found: not found"
UNAVAILABLE_TEXT = "unavailable: permissions could not be read; retry later"
EMPLOYEES_SOURCE = canary_source_id("employees")
RECRUITING_SOURCE = canary_source_id("recruiting")
NARROWING_DEFAULTS = {"project_ids": PROJECT_A, "source_ids": str(EMPLOYEES_SOURCE)}
"""An ID an operator might set as the default of each narrowing list."""
MALFORMED_NARROWING: dict[str, tuple[str, list[str]]] = {
    "over_20": ("project_ids", [f"canary-project-{number}" for number in range(21)]),
    "space": ("source_ids", ["src canary"]),
    "non_ascii": ("source_ids", ["src\u00e7"]),
    "padded_over_128": ("source_ids", [" " + "x" * 128]),
    "nul": ("source_ids", ["src\u0000canary"]),
}
"""Malformed lists a client might send, each with the field it is sent as, by test ID."""


def _bearer(key: str) -> str:
    return f"Bearer {key}"


@dataclasses.dataclass
class _ReaderDoubles:
    """Recording backends behind a real reader catalog.

    Attributes:
        retrieval: Records every search and entity lookup.
        graph: Records every graph read.
        knowledge: Records every knowledge read.
    """

    retrieval: RecordingRetrieval = dataclasses.field(default_factory=RecordingRetrieval)
    graph: RecordingStore = dataclasses.field(default_factory=RecordingStore)
    knowledge: RecordingStore = dataclasses.field(default_factory=RecordingStore)

    def catalog(self) -> list:
        """Build the reader catalog over these doubles."""
        runtime = SimpleNamespace(
            retrieval=self.retrieval, graph=self.graph, knowledge=self.knowledge
        )
        return build_reader_tool_catalog(runtime, KnowledgeReferenceStore())

    def untouched(self) -> bool:
        """Whether no backend was read."""
        return not (self.retrieval.requests or self.graph.calls or self.knowledge.calls)


def _metered(registry: McpServer) -> InMemoryMetricReader:
    """Point the registry's telemetry at a fresh in-memory reader, and return the reader."""
    metrics = InMemoryMetricReader()
    registry.telemetry = McpTelemetry(
        meter=MeterProvider(metric_readers=[metrics]).get_meter("test")
    )
    return metrics


def _tool_calls(metrics: InMemoryMetricReader) -> dict[tuple[str, str], int]:
    """Return the tool-call counts by tool label and status."""
    data = metrics.get_metrics_data()
    if data is None:
        return {}
    return {
        (str(point.attributes["tool"]), str(point.attributes["status"])): int(point.value)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == TOOL_CALLS
        for point in metric.data.data_points
    }


def _malformed(field: str) -> str:
    """Return the one refusal text of a malformed ``field`` list."""
    return (
        f"{field} must be a list of 1 to 20 unique IDs, each 1 to 128 ASCII letters, "
        "digits, '.', '_', ':' or '-', starting with a letter or digit"
    )


def _catalog_specs() -> list[ToolSpec]:
    """Return every spec the default reader catalog builds, closed tools included."""
    return McpServer(audit=McpAuditLog()).catalog_specs()


def _configuration_store(path: Path, configuration: McpConfiguration) -> McpConfigurationStore:
    """Return a store over the reader catalog that saves to ``path``, as the editor does."""
    return McpConfigurationStore(
        path=path,
        configuration=configuration,
        specs=_catalog_specs(),
        audit=McpAuditLog(),
        environment={},
    )


async def _caller(access: CanaryAccess) -> CallerAccess:
    return await access.service.context_for_key(access.keys[READER_KEY])


async def _tool_error(client: Client, name: str, arguments: Mapping[str, object]) -> str:
    """Call ``name`` over MCP and return the text of the error it must answer."""
    with pytest.raises(ToolError) as raised:
        await client.call_tool(name, dict(arguments))
    return str(raised.value)


async def _route(app: object, method: str, path: str, **kwargs: object) -> httpx.Response:
    """Send one request to the served app with the reader's key."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url=BASE_URL,
    ) as http:
        return await http.request(method, path, **kwargs)  # type: ignore[arg-type]


async def _playground(
    app: object, key: str, name: str, arguments: Mapping[str, object] | None = None
) -> httpx.Response:
    """Call one tool through the Tool Playground route, with no arguments when none are given."""
    return await _route(
        app,
        "POST",
        CALL_ROUTE,
        headers={"Authorization": _bearer(key)},
        json={"name": name, "arguments": dict(arguments or {})},
    )


async def _refusals(
    app: object, key: str, name: str
) -> tuple[str, str, tuple[int, object], tuple[int, object]]:
    """Answer ``name`` and the unknown tool over MCP and the playground, in that order."""
    async with mcp_client(app, _bearer(key)) as client:  # type: ignore[arg-type]
        closed = await _tool_error(client, name, {})
        unknown = await _tool_error(client, UNKNOWN_TOOL, {})
    closed_call = await _playground(app, key, name)
    unknown_call = await _playground(app, key, UNKNOWN_TOOL)
    return (
        closed,
        unknown,
        (closed_call.status_code, closed_call.json()),
        (unknown_call.status_code, unknown_call.json()),
    )


def _as_unknown(answer: object, name: str) -> object:
    """Return ``answer`` with the closed tool's name replaced by the unknown tool's."""
    if isinstance(answer, str):
        return answer.replace(name, UNKNOWN_TOOL)
    if isinstance(answer, tuple):
        return tuple(_as_unknown(item, name) for item in answer)
    if isinstance(answer, dict):
        return {key: _as_unknown(value, name) for key, value in answer.items()}
    return answer


async def _narrowed_search(
    access: CanaryAccess, retrieval: RecordingRetrieval, key_name: str, **narrowing: object
) -> str | None:
    """Call ``vector_search`` over MCP with ``narrowing`` as the key ``key_name``.

    Args:
        access: The canary store and access service to serve.
        retrieval: The recording retrieval reader the tool searches.
        key_name: The canary key that calls.
        **narrowing: The ``project_ids`` or ``source_ids`` arguments of the call.

    Returns:
        The error text the client got, or ``None`` when the search ran.
    """
    app, _ = served_app(access, tools=[VectorSearchTool(reader=retrieval)])
    async with app.router.lifespan_context(app):
        async with mcp_client(app, _bearer(access.keys[key_name])) as client:
            try:
                await client.call_tool("vector_search", {"query": "q", **narrowing})
            except ToolError as error:
                return str(error)
    return None


@pytest.mark.asyncio
async def test_graph_and_entity_tools_are_not_listed() -> None:
    """A key holder sees only the five read tools that filter by its grants.

    MCP ``tools/list``, the health route's count, the catalog route and the launcher's
    tool names all come from the registry's listing.

    Kills: ``list_tools`` not leaving out the closed tools, which registers them on FastMCP
    and advertises them to every client; and a closed tool missing from the closed set.
    """
    access = canary_access()
    app, registry = served_app(access)
    key = access.keys[READER_KEY]

    async with app.router.lifespan_context(app):
        async with mcp_client(app, _bearer(key)) as client:
            listed = [tool.name for tool in await client.list_tools()]
        health = await _route(app, "GET", HEALTH_ROUTE)
        catalog_route = await _route(
            app, "GET", CATALOG_ROUTE, headers={"Authorization": _bearer(key)}
        )

    assert listed == EXPECTED_READER_TOOLS
    assert health.json()["tool_count"] == len(EXPECTED_READER_TOOLS)
    assert [tool["name"] for tool in catalog_route.json()["tools"]] == EXPECTED_READER_TOOLS
    assert _tool_names(registry) == EXPECTED_READER_TOOLS
    assert frozenset(CLOSED_TOOLS) == catalog.CLOSED_UNDER_ACL


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CLOSED_TOOLS)
async def test_closed_tool_call_is_refused_like_an_unknown_tool(name: str) -> None:
    """A closed tool's call answers as an unknown tool's does, and reaches no backend.

    The tool is built over recording backends, so a call that ran it would show. The
    registry refuses it before the caller's access is checked, so no permission read is
    made, and each refusal is audited and counted under the unknown-tool label.

    Kills: a closed tool still callable through MCP, the Tool Playground or the
    registry; and a closed tool refused after the access check, which reads the
    permission store and answers a tenant outside the grants as not found.
    """
    access = canary_access()
    doubles = _ReaderDoubles()
    app, registry = served_app(access, tools=doubles.catalog())
    metrics = _metered(registry)
    key = access.keys[READER_KEY]
    hr = await _caller(access)

    async with app.router.lifespan_context(app):
        closed, unknown, closed_call, unknown_call = await _refusals(app, key, name)
    locates = access.store.calls["locate"]
    with pytest.raises(ValueError) as raised:
        await registry.call_tool(name, {"tenant_id": TENANT_B}, caller=hr)

    assert _as_unknown(closed, name) == unknown
    assert _as_unknown(closed_call, name) == unknown_call
    assert closed_call[0] == 422
    assert str(raised.value) == f"Unknown MCP tool: {name}"
    assert access.store.calls["locate"] == locates
    last = registry.audit.entries[-1]
    assert (last["tool"], last["error_type"], last["principal_id"]) == (
        name,
        "ValueError",
        hr.caller.principal_id,
    )
    assert _tool_calls(metrics) == {("unknown", "refused"): 5}
    assert doubles.untouched()


@pytest.mark.asyncio
async def test_configuration_cannot_reopen_a_closed_tool() -> None:
    """A configuration that enables a closed tool, globally and for a tenant, changes nothing.

    The packaged configuration names all twelve tools, and still loads against the
    registry's catalog.

    Kills: ``list_tools`` consulting the configuration before the closed set, which lists
    a closed tool that a configuration enables; and configuration validated against the
    served tools, which refuses every configuration file that names a closed tool.
    """
    enabled = {"graph_path_search": {"enabled": True}}
    configuration = McpConfiguration.model_validate(
        {"tools": enabled, "tenants": {TENANT_A: {"tools": enabled}}}
    )
    access = canary_access()
    doubles = _ReaderDoubles()
    app, registry = served_app(access, tools=doubles.catalog(), configuration=configuration)
    key = access.keys[READER_KEY]
    hr = await _caller(access)

    async with app.router.lifespan_context(app):
        async with mcp_client(app, _bearer(key)) as client:
            listed = [tool.name for tool in await client.list_tools()]
        closed, unknown, closed_call, unknown_call = await _refusals(app, key, "graph_path_search")
    with pytest.raises(ValueError, match="^Unknown MCP tool: graph_path_search$"):
        await registry.call_tool("graph_path_search", {}, caller=hr)
    packaged = McpConfigurationStore.load(
        path=_PACKAGED_CONFIG_PATH,
        specs=registry.catalog_specs(),
        audit=registry.audit,
        environment={},
    )

    assert listed == EXPECTED_READER_TOOLS
    assert [spec.name for spec in registry.list_tools(TENANT_A)] == EXPECTED_READER_TOOLS
    assert _as_unknown(closed, "graph_path_search") == unknown
    assert _as_unknown(closed_call, "graph_path_search") == unknown_call
    assert list(packaged.snapshot().tools) == CATALOG_TOOLS
    assert doubles.untouched()


@pytest.mark.parametrize("scope", ["global", "tenant"])
@pytest.mark.parametrize("field", ["project_ids", "source_ids"])
def test_configured_narrowing_default_is_refused(tmp_path: Path, field: str, scope: str) -> None:
    """A ``vector_search`` default for a narrowing list is refused at load and on save.

    The access check reads only the caller's own arguments, so such a default would be
    advertised in the schema and never narrow anything. The configuration editor saves
    through ``replace``, which refuses it before writing.

    Kills: the narrowing lists left out of the protected defaults, which loads a default
    that is then silently dropped.
    """
    tools = {"vector_search": {"defaults": {field: [NARROWING_DEFAULTS[field]]}}}
    raw = {"tools": tools} if scope == "global" else {"tenants": {TENANT_A: {"tools": tools}}}
    path = tmp_path / "mcp.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    editor = _configuration_store(tmp_path / "edited.yaml", McpConfiguration())
    refusal = (
        f"^MCP tool vector_search must not default required, tenant or narrowing fields: {field}$"
    )

    with pytest.raises(ValueError, match=refusal):
        McpConfigurationStore.load(
            path=path, specs=_catalog_specs(), audit=McpAuditLog(), environment={}
        )
    with pytest.raises(ValueError, match=refusal):
        editor.replace(McpConfiguration.model_validate(raw), principal_id="owner-1")

    assert editor.snapshot() == McpConfiguration()
    assert not editor.path.exists()


def test_configured_list_sources_scope_default_still_loads(tmp_path: Path) -> None:
    """``list_sources`` takes source scope IDs under ``source_ids``, and a default for them loads.

    Kills: the narrowing names protected for every tool, which refuses a working
    ``list_sources`` filter at startup and in the configuration editor.
    """
    raw = {"tools": {"list_sources": {"defaults": {"source_ids": ["canary-employees"]}}}}
    path = tmp_path / "mcp.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    editor = _configuration_store(tmp_path / "edited.yaml", McpConfiguration())

    loaded = McpConfigurationStore.load(
        path=path, specs=_catalog_specs(), audit=McpAuditLog(), environment={}
    )
    editor.replace(McpConfiguration.model_validate(raw), principal_id="owner-1")

    assert loaded.resolve("list_sources", None).defaults["source_ids"] == ["canary-employees"]
    assert editor.resolve("list_sources", None).defaults["source_ids"] == ["canary-employees"]


@pytest.mark.asyncio
async def test_vector_search_offers_flat_mode_only() -> None:
    """``vector_search`` advertises the flat mode alone, with no graph observation.

    A call asking for graph expansion or graph observation is refused by the schema
    before the tool runs, so it never reaches retrieval.

    Kills: the schema left offering every mode or ``observe_graph``, which lets the call
    reach retrieval, where only the closed graph check stops it.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    registry = McpServer(
        tools=[VectorSearchTool(reader=retrieval)], audit=McpAuditLog(), access=access.service
    )
    hr = await _caller(access)
    (spec,) = registry.list_tools()
    properties = spec.input_schema["properties"]

    for arguments in ({"mode": "local_semantic"}, {"observe_graph": True}):
        with pytest.raises(ValueError, match=SCHEMA_REFUSAL):
            await registry.call_tool("vector_search", {"query": "q", **arguments}, caller=hr)
    refused = list(retrieval.requests)
    await registry.call_tool("vector_search", {"query": "q", "mode": "flat"}, caller=hr)

    assert properties["mode"]["enum"] == ["flat"]
    assert "observe_graph" not in properties
    assert refused == []
    assert len(retrieval.requests) == 1


@pytest.mark.asyncio
async def test_graph_closed_inside_retrieval_reads_forbidden() -> None:
    """A facet filter that retrieval refuses as closed graph search answers ``forbidden``.

    Retrieval refuses a ``facet.*`` filter with ``GraphSearchClosedError``. The test
    double raises the same error, and the client reads the fixed forbidden text.

    Kills: the closed graph refusal masked as ``backend_unavailable`` by the tool's
    failure handling, over the real transport.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    retrieval.failure = GraphSearchClosedError("graph search is closed")
    app, _ = served_app(access, tools=[VectorSearchTool(reader=retrieval)])

    async with app.router.lifespan_context(app):
        async with mcp_client(app, _bearer(access.keys[READER_KEY])) as client:
            text = await _tool_error(
                client, "vector_search", {"query": "q", "filters": {"facet.status": "open"}}
            )

    assert text == "forbidden: forbidden"
    assert len(retrieval.requests) == 1


def test_every_served_tool_is_read_only() -> None:
    """Each tool the default registry serves reads only, and says so to clients.

    Kills: an admin or write tool added to the reader catalog, or a served tool that
    stops advertising itself as read-only.
    """
    registry = McpServer(audit=McpAuditLog())

    specs = registry.list_tools()

    assert [spec.name for spec in specs] == EXPECTED_READER_TOOLS
    for spec in specs:
        assert spec.capability == "read", spec.name
        assert spec.behavior is not None, spec.name
        assert spec.behavior.read_only, spec.name


@pytest.mark.parametrize("capability", ["write", "ingestion", "admin"])
@pytest.mark.parametrize("supplied", ["tools", "invoker"])
def test_registry_refuses_a_non_read_tool(capability: str, supplied: str) -> None:
    """A registry given a tool that is not a read tool refuses to start, naming the tool.

    The tool reaches the registry either as its catalog or through its invoker.

    Kills: the registry's read-only invariant removed, or checked only for a catalog
    passed as ``tools``.
    """
    tool = RecordingTool()
    tool.spec = dataclasses.replace(RecordingTool.spec, capability=capability)  # type: ignore[arg-type]
    arguments: dict[str, object] = (
        {"tools": [tool]} if supplied == "tools" else {"invoker": ToolInvoker([tool])}
    )

    with pytest.raises(HarborInvariantError, match=RECORDING_PROBE):
        McpServer(audit=McpAuditLog(), **arguments)  # type: ignore[arg-type]


def test_server_instructions_name_only_served_tools() -> None:
    """The reader server's instructions name every served tool and no closed one.

    Kills: instructions that still send a client model to a closed tool or to the
    ``local_semantic`` mode, or that leave out a served tool.
    """
    for name in EXPECTED_READER_TOOLS:
        assert name in _SERVER_INSTRUCTIONS, name
    for name in [*CLOSED_TOOLS, "local_semantic"]:
        assert name not in _SERVER_INSTRUCTIONS, name


def test_served_tool_descriptions_name_no_closed_tool() -> None:
    """No served tool description or field description offers a closed path.

    A closed path is a closed tool, a closed mode or argument, or the entity filter.

    Kills: a description that sends a client model to a hidden tool, such as ``list_sources``
    recommending ``resolve_graph_nodes``, which then answers as an unknown tool, and the
    ``vector_search`` filters description promising that ``facet.<name>`` filters
    source-entity cards, which answers forbidden.
    """
    texts = [
        text
        for spec in McpServer(audit=McpAuditLog()).list_tools()
        for text in (
            spec.description,
            *_descriptions(spec.input_schema),
            *_descriptions(spec.output_schema),
        )
    ]

    offered = [*CLOSED_TOOLS, *CLOSED_PROMISES]
    assert sorted({name for name in offered for text in texts if name in text}) == []


def _descriptions(schema: object) -> list[str]:
    """Return every ``description`` text anywhere in a JSON schema."""
    if isinstance(schema, Mapping):
        description = schema.get("description")
        own = [description] if isinstance(description, str) else []
        return own + [text for value in schema.values() for text in _descriptions(value)]
    if isinstance(schema, list):
        return [text for item in schema for text in _descriptions(item)]
    return []


@pytest.mark.asyncio
async def test_named_project_only_narrows_the_scope() -> None:
    """hr.user naming project A, which its grants cover in part, searches its sources there.

    Kills: a partly covered project widened to the whole project, or answered not found.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()

    error = await _narrowed_search(access, retrieval, READER_KEY, project_ids=[PROJECT_A])

    assert error is None
    assert retrieval.requests[0].access.scope == AccessScope(
        tenant_id=TenantId(TENANT_A),
        coverage=ScopeCoverage.PARTIAL,
        source_ids=frozenset({EMPLOYEES_SOURCE, RECRUITING_SOURCE}),
    )


@pytest.mark.asyncio
async def test_narrowing_to_an_ungranted_source_is_not_found_like_a_random_source() -> None:
    """eng.user naming the EMPLOYEES source gets the answer a source that does not exist gets.

    Neither call reaches retrieval.

    Kills: the narrowing ignored, which searches eng.user's whole scope; and an existing
    source outside the grants told apart from a missing one.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()

    ungranted = await _narrowed_search(
        access, retrieval, ENGINEER_KEY, source_ids=[EMPLOYEES_SOURCE]
    )
    missing = await _narrowed_search(access, retrieval, ENGINEER_KEY, source_ids=["src_random"])

    assert ungranted == NOT_FOUND_TEXT
    assert missing == NOT_FOUND_TEXT
    assert retrieval.requests == []


@pytest.mark.asyncio
async def test_listed_source_label_is_accepted_as_narrowing() -> None:
    """hr.user naming the EMPLOYEES source by its ACL source ID searches that source alone.

    Kills: the narrowing ignored, which keeps the RECRUITING source in the scope; and the two ID
    kinds mixed up in code, such as source IDs read as project IDs.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()

    error = await _narrowed_search(access, retrieval, READER_KEY, source_ids=[EMPLOYEES_SOURCE])

    assert error is None
    assert retrieval.requests[0].access.scope == AccessScope(
        tenant_id=TenantId(TENANT_A),
        coverage=ScopeCoverage.PARTIAL,
        source_ids=frozenset({EMPLOYEES_SOURCE}),
    )


@pytest.mark.asyncio
async def test_narrowing_lookup_outage_reports_unavailable() -> None:
    """A permission outage while the named sources are looked up answers ``unavailable``.

    Opening the session verifies the key, so the call itself passes the key check from the
    cache and the outage reaches the lookup of the named source.

    Kills: a lookup failure reported as not found, which hides an outage behind an answer
    the caller reads as "no such source".
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, _ = served_app(access, tools=[VectorSearchTool(reader=retrieval)])

    async with app.router.lifespan_context(app):
        async with mcp_client(app, _bearer(access.keys[READER_KEY])) as client:
            await client.list_tools()
            key_lookups = access.store.calls["load_key"]
            lookups = access.store.calls["locate"]
            access.store.fail = True
            text = await _tool_error(
                client, "vector_search", {"query": "q", "source_ids": [EMPLOYEES_SOURCE]}
            )

    assert text == UNAVAILABLE_TEXT
    assert retrieval.requests == []
    assert access.store.calls["load_key"] == key_lookups
    assert access.store.calls["locate"] == lookups + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"), list(MALFORMED_NARROWING.values()), ids=list(MALFORMED_NARROWING)
)
async def test_malformed_narrowing_is_the_callers_mistake(field: str, value: list[str]) -> None:
    """A malformed list is refused with the fixed text, before any lookup or search.

    Kills: the validation error masked as an internal error, or read as not found; an ID
    outside the HTTP ID pattern, or a padded over-long one, reaching ``locate`` and
    answering not found where the HTTP search answers 422.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()

    error = await _narrowed_search(access, retrieval, READER_KEY, **{field: value})

    assert error is not None
    assert _malformed(field) in error
    assert not error.startswith("not_found:")
    assert access.store.calls["locate"] == 0
    assert retrieval.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["project_ids", "source_ids"])
async def test_empty_narrowing_list_is_refused_as_invalid_arguments(field: str) -> None:
    """An empty project or source list is the caller's mistake, never a whole-scope search.

    Over MCP the client reads the field's fixed refusal. The Tool Playground answers it
    with the status and body shape of a schema mismatch. Neither call looks anything up
    or searches.

    Kills: an empty list read as no narrowing, which searches the caller's whole scope;
    and ``access_request`` accepting the empty list, which leaves only the schema to
    refuse it.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, _ = served_app(access, tools=[VectorSearchTool(reader=retrieval)])
    key = access.keys[READER_KEY]

    async with app.router.lifespan_context(app):
        async with mcp_client(app, _bearer(key)) as client:
            text = await _tool_error(client, "vector_search", {"query": "q", field: []})
        empty = await _playground(app, key, "vector_search", {"query": "q", field: []})
        mismatch = await _playground(app, key, "vector_search", {"query": "q", "no_such": 1})

    assert _malformed(field) in text
    assert not text.startswith("not_found:")
    assert empty.status_code == mismatch.status_code == 422
    assert empty.json() == {"error": _malformed(field)}
    assert set(empty.json()) == set(mismatch.json())
    assert access.store.calls["locate"] == 0
    assert retrieval.requests == []
