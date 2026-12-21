"""The reader tools through the registry and the FastMCP transport, over fake readers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from acl_support import reader_callers, reader_context, tenant_reader
from catalog_support import CLOSED_ON_MCP, EXPECTED_READER_TOOLS

from harborrag_core.ingestion import (
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
    ReadableSource,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.source_catalog import SourceEntityFacet
from harborrag_engine.tools.reader_catalog import (
    FETCH_EVIDENCE_SPEC,
    GET_DOCUMENT_CONTEXT_SPEC,
    LIST_SOURCES_SPEC,
)
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfigurationStore
from harborrag_mcp_server.server import McpServer, create_mcp_server
from harborrag_runtime.reader_contracts import (
    DOCUMENT_CONTEXT_LIMIT,
    EVIDENCE_BATCH_LIMIT,
    SOURCE_LIST_LIMIT,
    DocumentListResponse,
    DocumentMetadata,
)
from harborrag_runtime.sdk import (
    DocumentContextResponse,
    EvidenceReadItem,
    EvidenceReadResponse,
    GraphNodeResolveResponse,
    SourceListResponse,
)

pytestmark = pytest.mark.unit


def _node(key: str) -> GraphNodeRecord:
    return GraphNodeRecord(
        node_key=key,
        node_kind=KnowledgeNodeKind.SOURCE_ENTITY,
        entity_type=GraphEntityType.GITHUB_REPOSITORY,
        logical_id=f"provider-{key}",
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        owner_id="tenant-1",
        source_scope_id="source-1",
        title="Payments",
    )


@dataclass
class FakeReaderKnowledge:
    """Reader knowledge service that records requests and answers with fixtures.

    Attributes:
        evidence_requests: ``read_evidence`` requests received.
        context_requests: ``get_document_context`` requests received.
        source_requests: ``list_sources`` requests received.
        node_requests: ``resolve_graph_nodes`` requests received.
        document_requests: ``list_documents`` requests received.
    """

    evidence_requests: list[object] = field(default_factory=list)
    context_requests: list[object] = field(default_factory=list)
    source_requests: list[object] = field(default_factory=list)
    node_requests: list[object] = field(default_factory=list)
    document_requests: list[object] = field(default_factory=list)

    async def list_documents(self, request):
        """Record the request and return one page of fixture documents."""
        self.document_requests.append(request)
        page = 2 if request.after_document_id else 1
        return DocumentListResponse(
            f"documents-{page}",
            (DocumentMetadata(f"document-{page}", "version-1", "Guide", "source-1", "local", 2),),
            "document-1" if page == 1 else None,
        )

    async def read_evidence(self, request):
        """Record the request; only ``chunk-1`` is available."""
        self.evidence_requests.append(request)
        items = tuple(
            EvidenceReadItem(
                item.chunk_id,
                "available" if item.chunk_id == "chunk-1" else "unavailable",
                text="Canonical evidence" if item.chunk_id == "chunk-1" else None,
                document_id="document-1" if item.chunk_id == "chunk-1" else None,
                document_version_id="version-1" if item.chunk_id == "chunk-1" else None,
                source_scope_id="source-1" if item.chunk_id == "chunk-1" else None,
                connector_type="local" if item.chunk_id == "chunk-1" else None,
                chunk_kind=("text",) if item.chunk_id == "chunk-1" else (),
                ordinal=0 if item.chunk_id == "chunk-1" else None,
                section_path=("Overview",) if item.chunk_id == "chunk-1" else (),
                citation_locator={"start_line": 1} if item.chunk_id == "chunk-1" else {},
            )
            for item in request.items
        )
        return EvidenceReadResponse("evidence-1", items)

    async def get_document_context(self, request):
        """Record the request and return a one-chunk window at its offset."""
        self.context_requests.append(request)
        offset = request.offset
        return DocumentContextResponse(
            request_id=f"context-{offset}",
            outcome="ok",
            document_id=request.document_id,
            document_version_id="version-1",
            chunks=(_context_chunk(f"chunk-{offset + 1}", offset),),
            outline=(("Overview",),) if request.include_outline else (),
            next_offset=offset + 1 if offset == 0 else None,
            document_title="Guide",
        )

    async def list_sources(self, request):
        """Record the request and return fixture sources."""
        self.source_requests.append(request)
        page = 2 if request.after_source_scope_id else 1
        value = ReadableSource(
            source_scope_id=f"source-{page}",
            connector_type="local",
            display_name=f"Local source {page}",
            ingestion_state="COMPLETED",
            last_source_check_at=datetime(2026, 9, page, tzinfo=UTC),
            active_document_count=page,
            entity_facets=(
                (SourceEntityFacet(name="skill_set", type="text", field="Skill Set"),)
                if page == 1
                else ()
            ),
            entity_summaries="idle" if page == 1 else "disabled",
            labels=SourceLabels("tenant-1", "prj_1", f"src_{page}"),
        )
        return SourceListResponse(f"sources-{page}", (value,), has_more=page == 1)

    async def resolve_graph_nodes(self, request):
        """Record the request and return fixture graph nodes."""
        self.node_requests.append(request)
        return GraphNodeResolveResponse("nodes-1", (_node("node-1"), _node("node-2")))


def test_reader_transport_bounds_share_the_runtime_contract() -> None:
    """The reader tools' schema bounds are the runtime contract's limits."""
    evidence = FETCH_EVIDENCE_SPEC.input_schema["properties"]["items"]
    context = GET_DOCUMENT_CONTEXT_SPEC.input_schema["properties"]["limit"]
    sources = LIST_SOURCES_SPEC.input_schema["properties"]["limit"]

    assert evidence["maxItems"] == EVIDENCE_BATCH_LIMIT
    assert context["maximum"] == context["default"] == DOCUMENT_CONTEXT_LIMIT
    assert sources["maximum"] == sources["default"] == SOURCE_LIST_LIMIT


def _context_chunk(chunk_id: str, ordinal: int):
    from harborrag_runtime.contracts import DocumentContextChunk

    return DocumentContextChunk(
        chunk_id,
        ordinal,
        "evidence",
        f"Context {ordinal}",
        ("text",),
        ("Overview",),
        {"start_line": ordinal + 1},
    )


@dataclass
class FakeRuntime:
    """Runtime whose knowledge service is a ``FakeReaderKnowledge``.

    Attributes:
        knowledge: The fake reader knowledge service.
    """

    knowledge: FakeReaderKnowledge = field(default_factory=FakeReaderKnowledge)


@pytest.mark.asyncio
async def test_default_catalog_lists_the_served_reader_tools() -> None:
    """The default catalog lists the served reader tools, ``whoami`` argument-free."""
    server = McpServer(runtime=FakeRuntime())  # type: ignore[arg-type]
    specs = {spec.name: spec for spec in server.list_tools()}
    assert list(specs) == EXPECTED_READER_TOOLS
    assert specs["whoami"].input_schema == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


@CLOSED_ON_MCP
@pytest.mark.asyncio
async def test_document_inventory_cursor_is_bound_to_tenant_and_principal() -> None:
    """A document list cursor works only for the tenant and principal it was made for."""
    runtime = FakeRuntime()
    server = McpServer(runtime=runtime)  # type: ignore[arg-type]
    first = await server.call_tool(
        "list_documents", {"tenant_id": "tenant-1", "limit": 1}, context=reader_context("tenant-1")
    )
    assert first["documents"][0]["document_id"] == "document-1"
    assert first["completion"]["complete"] is False
    cursor = first["next_cursor"]
    for tenant, principal in (("tenant-2", "reader-1"), ("tenant-1", "reader-2")):
        denied = await server.call_tool(
            "list_documents",
            {"tenant_id": tenant, "cursor": cursor},
            context=reader_context(tenant, principal),
        )
        assert denied["ok"] is False
    second = await server.call_tool(
        "list_documents",
        {"tenant_id": "tenant-1", "cursor": cursor},
        context=reader_context("tenant-1"),
    )
    assert second["documents"][0]["document_id"] == "document-2"
    assert second["next_cursor"] is None


@pytest.mark.asyncio
async def test_fetch_evidence_preserves_mixed_batch_availability_and_expectations() -> None:
    """A mixed evidence batch keeps each item's availability and the expected versions."""
    runtime = FakeRuntime()
    result = await McpServer(runtime=runtime).call_tool(  # type: ignore[arg-type]
        "fetch_evidence",
        {
            "tenant_id": "tenant-1",
            "items": [
                {
                    "chunk_id": "chunk-1",
                    "expected_document_id": "document-1",
                    "expected_document_version_id": "version-1",
                },
                {"chunk_id": "hidden-or-missing"},
            ],
        },
        context=reader_context("tenant-1"),
    )

    assert [item["availability"] for item in result["items"]] == [
        "available",
        "unavailable",
    ]
    assert result["items"][0]["text"] == "Canonical evidence"
    assert result["items"][1]["document_id"] is None
    assert result["completion"] == {
        "complete": False,
        "reasons": ["unavailable"],
    }
    request = runtime.knowledge.evidence_requests[0]
    assert request.items[0].expected_document_version_id == "version-1"


@pytest.mark.asyncio
async def test_document_cursor_is_owner_bound_and_keeps_one_version() -> None:
    """The title rides along with each window, so no separate metadata read is needed."""
    runtime = FakeRuntime()
    server = McpServer(runtime=runtime)  # type: ignore[arg-type]
    first = await server.call_tool(
        "get_document_context",
        {
            "tenant_id": "tenant-1",
            "document_id": "document-1",
            "limit": 1,
            "include_outline": True,
        },
        context=reader_context("tenant-1"),
    )
    second = await server.call_tool(
        "get_document_context",
        {
            "tenant_id": "tenant-1",
            "document_id": "document-1",
            "limit": 1,
            "include_outline": True,
            "cursor": first["next_cursor"],
        },
        context=reader_context("tenant-1"),
    )
    denied = await server.call_tool(
        "get_document_context",
        {
            "tenant_id": "tenant-1",
            "document_id": "document-1",
            "cursor": first["next_cursor"],
        },
        context=reader_context("tenant-1", "reader-2"),
    )

    assert [item["chunk_id"] for item in first["chunks"]] == ["chunk-1"]
    assert [item["chunk_id"] for item in second["chunks"]] == ["chunk-2"]
    assert first["document_title"] == second["document_title"] == "Guide"
    assert runtime.knowledge.context_requests[1].expected_document_version_id == "version-1"
    assert denied == {
        "ok": False,
        "error": "cursor is unavailable",
        "error_code": "invalid_request",
    }


@pytest.mark.asyncio
async def test_source_pagination_is_explicit() -> None:
    """Sources page with a cursor, and each shows the facet vocabulary of its entities.

    Mutant killed: a cursor that keeps the scope alone, which skips its other sources.
    """
    runtime = FakeRuntime()
    server = McpServer(runtime=runtime)  # type: ignore[arg-type]
    sources = await server.call_tool(
        "list_sources", {"tenant_id": "tenant-1", "limit": 1}, context=reader_context("tenant-1")
    )
    next_sources = await server.call_tool(
        "list_sources",
        {"tenant_id": "tenant-1", "limit": 1, "cursor": sources["next_cursor"]},
        context=reader_context("tenant-1"),
    )

    assert [item["source_id"] for item in sources["sources"]] == ["source-1"]
    assert [item["source_id"] for item in next_sources["sources"]] == ["source-2"]
    resumed = runtime.knowledge.source_requests[-1]
    assert (resumed.after_source_scope_id, resumed.after_labels) == ("source-1", ("prj_1", "src_1"))
    assert sources["sources"][0]["entity_facets"] == [
        {"name": "skill_set", "type": "text", "field": "Skill Set"}
    ]
    assert sources["sources"][0]["entity_summaries"] == "idle"
    assert next_sources["sources"][0]["entity_facets"] == []
    assert next_sources["sources"][0]["entity_summaries"] == "disabled"
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(sources, LIST_SOURCES_SPEC.output_schema)
    jsonschema.validate(next_sources, LIST_SOURCES_SPEC.output_schema)


@pytest.mark.asyncio
async def test_a_cursor_alone_continues_a_page_of_another_size(tmp_path: Path) -> None:
    """With the shipped defaults, a cursor is enough to read on from a page the caller sized.

    Mutant killed: the configured default page size sent along with the cursor, which reads
    as another request and is refused.
    """
    runtime = FakeRuntime()
    server = McpServer(runtime=runtime)  # type: ignore[arg-type]
    server.configuration = McpConfigurationStore.load(
        path=Path(__file__).resolve().parents[3] / "config/mcp/server.yaml",
        specs=[tool.spec for tool in server.tools or ()],
        audit=McpAuditLog(path=tmp_path / "audit.jsonl"),
        environment={},
    )
    context = reader_context("tenant-1")
    sources = await server.call_tool("list_sources", {"limit": 1}, context=context)
    document = {"document_id": "document-1"}
    window = await server.call_tool(
        "get_document_context", {**document, "limit": 1, "include_outline": True}, context=context
    )

    more_sources = await server.call_tool(
        "list_sources", {"cursor": sources["next_cursor"]}, context=context
    )
    more_text = await server.call_tool(
        "get_document_context", {**document, "cursor": window["next_cursor"]}, context=context
    )

    assert [item["source_id"] for item in more_sources["sources"]] == ["source-2"]
    assert [item["chunk_id"] for item in more_text["chunks"]] == ["chunk-2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["project_ids", "source_ids"])
async def test_a_trusted_context_refuses_narrowing_it_would_not_apply(field: str) -> None:
    """Mutant killed: the lists ignored, so the call searches everything the context reaches."""
    server = McpServer(runtime=FakeRuntime())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="need a key"):
        await server.call_tool(
            "vector_search", {"query": "q", field: ["one"]}, context=reader_context("tenant-1")
        )


@CLOSED_ON_MCP
@pytest.mark.asyncio
async def test_graph_resolution_is_explicit() -> None:
    """An ambiguous title resolves to every candidate node, with content not yet known."""
    runtime = FakeRuntime()
    server = McpServer(runtime=runtime)  # type: ignore[arg-type]
    resolved = await server.call_tool(
        "resolve_graph_nodes",
        {
            "tenant_id": "tenant-1",
            "selector": {"kind": "exact_title", "value": "Payments"},
            "source_ids": ["source-1"],
        },
        context=reader_context("tenant-1"),
    )

    assert resolved["resolution"] == "ambiguous"
    assert [item["node_key"] for item in resolved["candidates"]] == ["node-1", "node-2"]
    assert all(item["content_availability"] == "unknown" for item in resolved["candidates"])


@pytest.mark.asyncio
async def test_new_reader_tool_runs_over_real_fastmcp_transport() -> None:
    """A reader tool runs for a key's caller over the real FastMCP transport."""
    fastmcp = pytest.importorskip("fastmcp")
    reader = tenant_reader("tenant-1")
    registry = McpServer(runtime=FakeRuntime(), access=reader.service)  # type: ignore[arg-type]
    transport = create_mcp_server(
        registry=registry, callers=reader_callers(reader), allow_unauthenticated_local=True
    )
    async with fastmcp.Client(transport) as client:
        result = await client.call_tool(
            "fetch_evidence",
            {"tenant_id": "tenant-1", "items": [{"chunk_id": "chunk-1"}]},
        )

    assert result.is_error is False
    assert result.structured_content["items"][0]["availability"] == "available"


@pytest.mark.asyncio
async def test_tool_reported_failure_sets_mcp_error_flag() -> None:
    """A tool's own reported failure reaches the client as an MCP error."""
    fastmcp = pytest.importorskip("fastmcp")
    reader = tenant_reader("tenant-1")
    transport = create_mcp_server(
        registry=McpServer(access=reader.service),
        callers=reader_callers(reader),
        allow_unauthenticated_local=True,
    )
    async with fastmcp.Client(transport) as client:
        result = await client.call_tool(
            "fetch_evidence",
            {"tenant_id": "tenant-1", "items": [{"chunk_id": "chunk-1"}]},
            raise_on_error=False,
        )

    assert result.is_error is True
    assert "reader backend is not configured" in result.content[0].text
