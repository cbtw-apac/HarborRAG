"""The HarborRAG Explorer MCP UI server reuses the audited reader boundary."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from types import SimpleNamespace

import fastmcp
import pytest
from acl_support import CanaryAccess, reader_callers, tenant_reader
from catalog_support import CLOSED_ON_MCP, EXPECTED_READER_TOOLS
from test_reader_tools import FakeReaderKnowledge

from harborrag_core.contracts.errors import (
    HarborAuthorizationUnavailableError,
    HarborConfigurationError,
)
from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_core.security.grants import CallerAccess
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfigurationStore
from harborrag_mcp_server.server import create_explorer_server, create_mcp_server
from harborrag_mcp_server.server.explorer import (
    EXPLORER_ENTRY_TOOL,
    explorer_modes,
    explorer_tool_names,
    views,
)
from harborrag_mcp_server.server.server import McpServer

pytestmark = pytest.mark.unit

EXPLORER_TOOLS = [
    "explorer_search",
    "explorer_read",
    "explorer_browse",
    EXPLORER_ENTRY_TOOL,
]
"""The Explorer's tools; the graph backend drops out while its reader tools are closed."""


@pytest.fixture(autouse=True)
def _ui_installed() -> None:
    """Skip each test, not the module, without the ``ui`` extra, so strict ACL runs see it."""
    pytest.importorskip("prefab_ui")


def _hit(chunk_id: str, text: str, score: float) -> RetrievalResult:
    return RetrievalResult(
        id=chunk_id,
        text=text,
        score=score,
        metadata={
            "document_id": "document-1",
            "document_version_id": "version-1",
            "record_kind": "evidence",
            "chunk_kind": ["text"],
            "connector_type": "local",
            "citation_locator": {},
            "quality_score": None,
            "retrieval_source": "qdrant-authoritative",
            "document_title": "Operations Guide",
            "section_path": ["Runbooks", "Failover"],
        },
    )


@dataclass
class _Retrieval:
    requests: list[object] = field(default_factory=list)

    async def search(self, request):
        self.requests.append(request)
        return SimpleNamespace(
            request_id="retrieval-1",
            lane=request.lane,
            results=(_hit("chunk-1", "Fail over the primary " * 40, 0.91),),
            diagnostics={
                "candidate_hits": 1,
                "stale_candidates": 0,
                "unpublished_candidates": 0,
                "malformed_candidates": 0,
                "search_window": 1,
                "graph_nodes": 0,
                "graph_relations": 0,
                "graph_truncated": False,
                "duration_ms": 0.0,
                "graph_documents": [],
            },
        )


@dataclass
class _Runtime:
    retrieval: _Retrieval = field(default_factory=_Retrieval)
    knowledge: FakeReaderKnowledge = field(default_factory=FakeReaderKnowledge)


_READER = tenant_reader("tenant-1", "acme")
"""The one key every Explorer call is made with; it reads ``tenant-1`` and ``acme`` whole."""


def _registry(runtime: _Runtime | None = None) -> McpServer:
    return McpServer(runtime=runtime or _Runtime(), audit=McpAuditLog(), access=_READER.service)  # type: ignore[arg-type]


def _explorer(registry: McpServer, keys: CanaryAccess = _READER) -> object:
    return create_explorer_server(
        registry=registry, callers=reader_callers(keys), allow_unauthenticated_local=True
    )


def _audited(registry: McpServer, tool: str) -> list[dict[str, object]]:
    return [entry for entry in registry.audit.entries if entry["tool"] == tool]


@pytest.mark.asyncio
async def test_the_reader_server_keeps_only_the_reader_catalog() -> None:
    """The reader server lists the reader tools and no Explorer tool."""
    transport = create_mcp_server(registry=_registry(), allow_unauthenticated_local=True)
    async with fastmcp.Client(transport) as client:
        names = [tool.name for tool in await client.list_tools()]

    assert names == EXPECTED_READER_TOOLS


@pytest.mark.asyncio
async def test_the_ui_server_serves_only_the_explorer_app() -> None:
    """The UI server lists the Explorer tools, with the entry tool visible to the model.

    Every choice and description it advertises is one the server can answer.

    Kills: an entity search mode, a document listing or a graph view advertised while
    their reader tools are closed, which a client can pick only to be told it is not
    enabled; and a browse call with no kind defaulting to the closed document listing.
    """
    transport = _explorer(_registry())
    async with fastmcp.Client(transport) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        resources = [str(resource.uri) for resource in await client.list_resources()]

    assert list(tools) == EXPLORER_TOOLS
    entry = tools[EXPLORER_ENTRY_TOOL]
    assert entry.meta["ui"]["visibility"] == ["model"]
    assert entry.meta["ui"]["resourceUri"] in resources
    assert entry.annotations is not None
    assert entry.annotations.read_only_hint is True
    for name in EXPLORER_TOOLS[:-1]:
        assert tools[name].meta["ui"]["visibility"] == ["app"]
    for name in (EXPLORER_ENTRY_TOOL, "explorer_search"):
        assert tools[name].input_schema["properties"]["mode"]["const"] == "evidence"
    kind = tools["explorer_browse"].input_schema["properties"]["kind"]
    assert (kind["const"], kind["default"]) == ("sources", "sources")
    advertised = f"{entry.description} {transport.instructions}"
    for closed in ("entities", "documents", "trace", "graph"):
        assert closed not in advertised
    assert "open_explorer" in (transport.instructions or "")


def test_the_ui_server_requires_authentication_like_the_reader_server() -> None:
    """Without authentication or local stdio, the UI server refuses to start."""
    with pytest.raises(RuntimeError, match="requires authentication"):
        create_explorer_server(registry=_registry())


@pytest.mark.asyncio
async def test_the_rendered_ui_calls_only_registered_backend_tools() -> None:
    """Evidence reaches the conversation only when the user chooses to send it."""
    async with fastmcp.Client(_explorer(_registry())) as client:
        registered = {tool.name for tool in await client.list_tools()}
        result = await client.call_tool(EXPLORER_ENTRY_TOOL, {"tenant_id": "tenant-1"})

    payload = json.dumps(result.structured_content)
    referenced = set(re.findall(r'"tool": "([^"]+)"', payload))
    assert referenced == set(EXPLORER_TOOLS[:-1])
    assert referenced <= registered
    state = result.structured_content["state"]
    assert state["tenant_id"] == "tenant-1"
    assert state["tab"] == "search"
    assert '"action": "sendMessage"' in payload
    assert '"action": "updateContext"' in payload
    assert result.content[0].text


@pytest.mark.asyncio
async def test_opening_with_a_query_runs_the_audited_vector_search() -> None:
    """Opening with a query runs the audited ``vector_search`` in the named tenant."""
    runtime = _Runtime()
    registry = _registry(runtime)
    async with fastmcp.Client(_explorer(registry)) as client:
        result = await client.call_tool(
            EXPLORER_ENTRY_TOOL, {"query": "failover", "tenant_id": "tenant-1"}
        )

    search = result.structured_content["state"]["search"]
    assert search["count"] == 1
    hit = search["hits"][0]
    assert hit["title"] == "Operations Guide"
    assert hit["section"] == "Runbooks / Failover"
    assert hit["evidence_id"] == "chunk-1"
    assert len(hit["snippet"]) <= views.SNIPPET_CHARACTERS
    assert "evidence chunk-1" in search["chat_message"]
    assert runtime.retrieval.requests, "the explorer must reach the reader runtime"
    audited = _audited(registry, "vector_search")
    assert [entry["event"] for entry in audited] == [
        "tool_invocation_attempted",
        "tool_invocation_completed",
    ]
    assert audited[-1]["tenant_id"] == "tenant-1"


@pytest.mark.asyncio
async def test_search_clamps_top_k_to_the_chosen_modes_ceiling() -> None:
    """A search asking for more results than the mode allows gets the mode's ceiling."""
    runtime = _Runtime()
    async with fastmcp.Client(_explorer(_registry(runtime))) as client:
        await client.call_tool(
            "explorer_search", {"query": "failover", "tenant_id": "tenant-1", "top_k": 500}
        )

    assert runtime.retrieval.requests[-1].top_k == 20


@pytest.mark.asyncio
async def test_reading_evidence_fetches_it_and_its_reading_window() -> None:
    """Reading evidence fetches it and the document window around it, both audited."""
    runtime = _Runtime()
    registry = _registry(runtime)
    async with fastmcp.Client(_explorer(registry)) as client:
        result = await client.call_tool(
            "explorer_read",
            {"tenant_id": "tenant-1", "evidence_id": "chunk-1", "document_id": "document-1"},
        )

    reader = result.structured_content
    assert reader["kind"] == "evidence"
    assert reader["text"] == "Canonical evidence"
    assert reader["section"] == "Overview"
    assert reader["chunks"], "the reading window around the evidence"
    assert "Cite evidence chunk-1" in reader["chat_message"]
    request = runtime.knowledge.evidence_requests[0].items[0]
    assert request.expected_document_id == "document-1"
    context = runtime.knowledge.context_requests[0]
    assert context.anchor_chunk_id == "chunk-1"
    assert [entry["tool"] for entry in registry.audit.entries][::2] == [
        "fetch_evidence",
        "get_document_context",
    ]


@pytest.mark.asyncio
async def test_unavailable_evidence_is_reported_not_shown() -> None:
    """Evidence the reader cannot serve is reported as unavailable."""
    async with fastmcp.Client(_explorer(_registry())) as client:
        result = await client.call_tool(
            "explorer_read",
            {"tenant_id": "tenant-1", "evidence_id": "chunk-9"},
            raise_on_error=False,
        )

    assert result.is_error is True
    assert "unavailable" in result.content[0].text


@CLOSED_ON_MCP
@pytest.mark.asyncio
async def test_documents_page_forward_and_open_in_the_reader() -> None:
    """The document list pages forward, and a document opens with its outline."""
    runtime = _Runtime()
    async with fastmcp.Client(_explorer(_registry(runtime))) as client:
        first = await client.call_tool(
            "explorer_browse", {"tenant_id": "tenant-1", "kind": "documents"}
        )
        cursor = first.structured_content["next_cursor"]
        second = await client.call_tool(
            "explorer_browse", {"tenant_id": "tenant-1", "kind": "documents", "cursor": cursor}
        )
        document = await client.call_tool(
            "explorer_read", {"tenant_id": "tenant-1", "document_id": "document-1"}
        )

    assert first.structured_content["rows"][0]["title"] == "Guide"
    assert cursor
    assert second.structured_content["rows"][0]["document_id"] == "document-2"
    reader = document.structured_content
    assert reader["kind"] == "document"
    assert reader["title"] == "Guide"
    assert reader["outline"] == ["Overview"]
    assert runtime.knowledge.context_requests[-1].include_outline is True


@CLOSED_ON_MCP
@pytest.mark.asyncio
async def test_graph_resolution_preserves_ambiguity() -> None:
    """An ambiguous graph node resolution shows every candidate."""
    async with fastmcp.Client(_explorer(_registry())) as client:
        result = await client.call_tool(
            "explorer_graph",
            {"tenant_id": "tenant-1", "action": "resolve", "value": "Payments"},
        )

    graph = result.structured_content
    assert [row["node_key"] for row in graph["candidates"]] == ["node-1", "node-2"]
    assert graph["summary"].startswith("ambiguous")


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_tenantless_backend_call_needs_a_caller() -> None:
    """Without a caller, a backend call that names no tenant is refused and audited.

    Kills: the refusal left out of the audit trail, and the error's own message sent
    instead of the fixed refusal text.
    """
    runtime = _Runtime()
    registry = _registry(runtime)
    explorer = create_explorer_server(registry=registry, allow_unauthenticated_local=True)
    async with fastmcp.Client(explorer) as client:
        result = await client.call_tool(
            "explorer_browse", {"kind": "sources"}, raise_on_error=False
        )

    assert result.is_error is True
    assert result.content[0].text == "unauthenticated: invalid API key"
    assert runtime.knowledge.source_requests == []
    assert [
        (entry["principal_id"], entry.get("error_type"))
        for entry in _audited(registry, "explorer_browse")
    ] == [("unauthenticated", None), ("unauthenticated", "HarborAuthError")]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_refusal_group_from_the_caller_source_is_refused_and_audited() -> None:
    """A group holding an access error from the caller source answers as its refusal.

    Kills: the Explorer classifying the caller's refusal by an exception type tuple, which
    lets the group escape unaudited instead of answering ``unavailable``.
    """
    runtime = _Runtime()
    registry = _registry(runtime)

    async def callers() -> CallerAccess:
        raise ExceptionGroup("task group", [HarborAuthorizationUnavailableError("tenant-1")])

    explorer = create_explorer_server(
        registry=registry, callers=callers, allow_unauthenticated_local=True
    )
    async with fastmcp.Client(explorer) as client:
        result = await client.call_tool(
            "explorer_browse", {"kind": "sources"}, raise_on_error=False
        )

    assert result.is_error is True
    assert result.content[0].text == "unavailable: permissions could not be read; retry later"
    assert runtime.knowledge.source_requests == []
    assert [
        (entry["principal_id"], entry.get("error_type"))
        for entry in _audited(registry, "explorer_browse")
    ] == [("unauthenticated", None), ("unauthenticated", "ExceptionGroup")]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_the_callers_tenant_fills_a_tenantless_call_and_cannot_be_widened() -> None:
    """A tenantless call runs in the caller's own tenant, and a tenant outside it is refused.

    Kills: the Explorer reading the tenant from token claims, and a typed tenant trusted
    without the access check.
    """
    keys = tenant_reader("tenant-1")
    runtime = _Runtime()
    registry = _registry(runtime)
    registry.access = keys.service
    async with fastmcp.Client(_explorer(registry, keys)) as client:
        listed = await client.call_tool("explorer_browse", {"kind": "sources"})
        refused = await client.call_tool(
            "explorer_browse", {"kind": "sources", "tenant_id": "tenant-2"}, raise_on_error=False
        )

    assert listed.structured_content["rows"][0]["name"] == "Local source 1"
    assert refused.is_error is True
    assert refused.content[0].text == "not_found: not found"
    (request,) = runtime.knowledge.source_requests
    assert request.access.tenant_id == "tenant-1"
    refusals = [
        entry
        for entry in _audited(registry, "list_sources")
        if entry.get("error_type") == "HarborNotFoundError"
    ]
    assert refusals, "a refused explorer call must leave an audit record"


def _configured(tmp_path, yaml: str) -> McpServer:
    config_path = tmp_path / "mcp.yaml"
    config_path.write_text("version: 1\ntools:\n" + yaml, encoding="utf-8")
    registry = _registry()
    registry.configuration = McpConfigurationStore.load(
        path=config_path, specs=registry.catalog_specs(), audit=McpAuditLog()
    )
    return registry


@pytest.mark.asyncio
async def test_the_explorer_follows_the_configured_reader_tools(tmp_path) -> None:
    """Disabled reader tools drop the Explorer modes and tools that use them.

    With ``vector_search`` off, search has no mode left, because entity search is closed
    under ACL, so ``explorer_search`` drops out. Reading keeps its evidence mode only, and
    the view opens on the first listing it renders.

    Kills: the view opening on the document listing, a tab that does not exist while
    ``list_documents`` is closed.
    """
    registry = _configured(
        tmp_path,
        "  vector_search:\n    enabled: false\n  get_document_context:\n    enabled: false\n",
    )
    assert explorer_tool_names(registry) == [*EXPLORER_TOOLS[1:3], EXPLORER_ENTRY_TOOL]
    assert list(explorer_modes(registry)["explorer_read"]) == ["evidence"]

    async with fastmcp.Client(_explorer(registry)) as client:
        refused = await client.call_tool(
            "explorer_read",
            {"tenant_id": "tenant-1", "document_id": "document-1"},
            raise_on_error=False,
        )
        opened = await client.call_tool(EXPLORER_ENTRY_TOOL, {"tenant_id": "tenant-1"})
    assert refused.is_error is True
    assert "not enabled" in refused.content[0].text
    view = json.dumps(opened.structured_content)
    assert opened.structured_content["state"]["tab"] == "sources"
    assert '"value": "sources"' in view
    assert '"value": "documents"' not in view


def test_a_server_with_nothing_to_explore_refuses_to_start(tmp_path) -> None:
    """With every reader tool the Explorer uses disabled, the UI server refuses to start."""
    disabled = "".join(
        f"  {name}:\n    enabled: false\n"
        for name in (
            "vector_search",
            "find_entities",
            "fetch_evidence",
            "get_document_context",
            "list_documents",
            "list_sources",
            "resolve_graph_nodes",
            "graph_subgraph_search",
        )
    )
    registry = _configured(tmp_path, disabled)
    assert explorer_tool_names(registry) == []
    with pytest.raises(HarborConfigurationError, match="disabled"):
        _explorer(registry)


def test_entities_rows_carry_their_first_evidence() -> None:
    """An entity row carries its rounded score, its attributes and its first evidence."""
    rows = views.entity_rows(
        {
            "matches": [
                {
                    "node_key": "jira:PAY-42",
                    "rank": 1,
                    "score": 0.87654,
                    "description": "Payments outage postmortem",
                    "coverage_mode": "complete",
                    "attributes": [{"name": "status", "values": ["Done"]}],
                    "evidence_chunk_ids": ["chunk-7", "chunk-8"],
                }
            ]
        }
    )

    assert rows == [
        {
            "rank": 1,
            "description": "Payments outage postmortem",
            "attributes": "status: Done",
            "score": 0.877,
            "coverage": "complete",
            "evidence_count": 2,
            "first_evidence_id": "chunk-7",
            "node_key": "jira:PAY-42",
        }
    ]


def test_the_neighborhood_chart_cannot_be_broken_by_titles() -> None:
    """Node titles cannot inject chart syntax into the neighborhood chart."""
    view = views.neighborhood(
        "node-1",
        {
            "nodes": [
                {"node_key": "node-1", "title": 'Evil"] --> x[click', "node_kind": "SourceEntity"},
                {"node_key": "node-2", "title": "Runbook", "node_kind": "SourceEntity"},
            ],
            "relations": [
                {
                    "relation_type": "links_to",
                    "source_node_key": "node-1",
                    "target_node_key": "node-2",
                    "origin": "source_declared",
                }
            ],
            "completion": {"complete": False, "reasons": ["max_nodes"]},
        },
    )

    chart = view["chart"].splitlines()
    assert chart[0] == "graph LR"
    assert chart[1] == '  n0["Evil -- x click"]'
    assert "  n0 -->|links_to| n1" in chart
    assert chart[-1] == "  style n0 stroke-width:3px"
    assert view["relations"][0]["target"] == "Runbook"
    assert view["summary"].endswith("(bounded; more exists)")


def test_ui_check_lists_only_the_explorer_tools(tmp_path, monkeypatch, capsys) -> None:
    """``harborrag-mcp-ui --check`` lists only the Explorer tools."""
    from harborrag_mcp_server.__main__ import ui_main

    monkeypatch.chdir(tmp_path)
    assert ui_main(["--check"]) == 0
    assert json.loads(capsys.readouterr().out) == EXPLORER_TOOLS


@pytest.mark.asyncio
async def test_reads_and_searches_clamp_to_the_tenants_own_limits(tmp_path) -> None:
    """Each tenant's configured limits clamp the Explorer's reads and searches."""
    config_path = tmp_path / "mcp.yaml"
    config_path.write_text(
        "version: 1\ntenants:\n  acme:\n    tools:\n"
        "      get_document_context:\n        defaults: {limit: 4}\n        limits: {limit: 4}\n"
        "      vector_search:\n        defaults: {top_k: 3}\n        limits: {top_k: 3}\n",
        encoding="utf-8",
    )
    runtime = _Runtime()
    registry = _registry(runtime)
    registry.configuration = McpConfigurationStore.load(
        path=config_path, specs=registry.list_tools(), audit=McpAuditLog(), environment={}
    )

    async with fastmcp.Client(_explorer(registry)) as client:
        document = await client.call_tool(
            "explorer_read", {"tenant_id": "acme", "document_id": "document-1"}
        )
        evidence = await client.call_tool(
            "explorer_read", {"tenant_id": "acme", "evidence_id": "chunk-1"}
        )
        await client.call_tool(
            "explorer_search", {"query": "failover", "tenant_id": "acme", "top_k": 20}
        )
        await client.call_tool(
            "explorer_read", {"tenant_id": "tenant-1", "document_id": "document-1"}
        )

    assert document.structured_content["kind"] == "document"
    assert evidence.structured_content["chunks"], "the window fits the tenant's limit"
    assert [request.limit for request in runtime.knowledge.context_requests] == [4, 4, 10]
    assert runtime.retrieval.requests[-1].top_k == 3


@pytest.mark.asyncio
async def test_a_failed_reading_window_still_shows_the_evidence(monkeypatch) -> None:
    """When the reading window fails, the evidence itself is still shown."""
    runtime = _Runtime()

    async def broken_context(request):
        raise RuntimeError("context backend is down")

    monkeypatch.setattr(runtime.knowledge, "get_document_context", broken_context)
    async with fastmcp.Client(_explorer(_registry(runtime))) as client:
        result = await client.call_tool(
            "explorer_read", {"tenant_id": "tenant-1", "evidence_id": "chunk-1"}
        )

    assert result.structured_content["kind"] == "evidence"
    assert result.structured_content["chunks"] == []
