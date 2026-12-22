"""Each MCP tool call leaves exactly one access decision record, with IDs and counts only.

A call over the MCP transport is recorded around the resolution of its caller, so a key
refused there is recorded too. A playground or in-process call that names a key caller is
recorded by the registry. A name no served tool has leaves no record once its caller is
resolved, and one named ``unknown`` when the caller cannot be. A call under a trusted
in-process context leaves none. Every key is synthetic and lives in memory; a test never
prints one.
"""

from __future__ import annotations

import secrets
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from acl_support import (
    BASE_URL,
    RECORDING_PROBE,
    CanaryAccess,
    RecordingAccessTelemetry,
    RecordingRetrieval,
    RecordingTool,
    canary_access,
    fastmcp_spans_on,
    mcp_client,
    reader_context,
    served_app,
    served_world,
    span_texts,
)
from fastmcp.client.client import CallToolResult
from fastmcp.exceptions import ToolError
from mcp.types import TextContent
from opentelemetry.metrics import NoOpMeter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAuthorizationUnavailableError,
)
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    TENANT_A,
    TENANT_B,
)
from harborrag_engine.security import AccessDecision, DecisionRecord, DropReason, Transport
from harborrag_engine.tools.catalog import CLOSED_UNDER_ACL
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_engine.tools.whoami import WhoAmITool
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfiguration, McpConfigurationStore
from harborrag_mcp_server.server.server import McpServer
from harborrag_runtime.observability.access_telemetry import (
    KEY_ID_ATTRIBUTE,
    RuntimeAccessTelemetry,
)
from harborrag_runtime.observability.mcp_telemetry import (
    TENANT_ATTRIBUTE,
    UNKNOWN_TOOL,
    McpTelemetry,
)
from harborrag_runtime.testing.acl_world import (
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_chunk_id,
)

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

SEARCH_TOOL = "vector_search"
WHOAMI_TOOL = "whoami"
EVIDENCE_TOOL = "fetch_evidence"
CALL_ROUTE = "/api/tools/call"
TOOL_CALLS = "harborrag.mcp.tool.calls"
SEARCH = {"query": "q"}
OWNER_TOKEN = secrets.token_urlsafe(32)
"""The static owner token served beside the keys; it has no caller."""
MADE_UP_TOOL = "no_such_tool"
SERVER_DETAIL = "CANARY-SERVER-DETAIL"
"""Text a server-side error carries, which no client, log or span may repeat."""
TYPED_TOOL = "CANARY-TYPED-TOOL"
"""A tool name a caller types into the playground, shaped like a canary token."""
CLOSED_TOOL = min(CLOSED_UNDER_ACL)
"""A tool in the reader catalog that is closed under ACL, so it is never served."""
EMPLOYEES_DOCUMENT = next(
    document
    for document in CANARY_CORPUS.documents
    if document.source_key == "employees" and document.name == CANARY_DOCUMENT_NAME
)
EMPLOYEES_CHUNK_ID = canary_chunk_id(EMPLOYEES_DOCUMENT, EMPLOYEES_DOCUMENT.superseded_versions + 1)
"""The chunk of the EMPLOYEES canary document's active version, which only hr.user may read."""


@dataclass(frozen=True)
class _Served:
    """A served registry over the canary permissions, and what it records.

    Attributes:
        access: The canary permission store, keys and access service.
        app: The ASGI app. Enter its lifespan once per test.
        registry: The registry the app serves.
        retrieval: The retrieval reader behind ``vector_search``.
        records: Where the registry's access decision records go.
        metrics: The reader of the registry's tool-call metrics.
        spans: The registry's finished tool-call spans.
    """

    access: CanaryAccess
    app: object
    registry: McpServer
    retrieval: RecordingRetrieval
    records: RecordingAccessTelemetry
    metrics: InMemoryMetricReader
    spans: InMemorySpanExporter


def _served() -> _Served:
    """Serve ``vector_search`` and ``whoami`` over the canary keys, beside the owner token."""
    access = canary_access()
    retrieval = RecordingRetrieval()
    records = RecordingAccessTelemetry()
    metrics = InMemoryMetricReader()
    spans = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(spans))
    app, registry = served_app(
        access,
        tools=[VectorSearchTool(reader=retrieval), WhoAmITool()],
        owner_token=OWNER_TOKEN,
        access_telemetry=records,
        telemetry=McpTelemetry(
            meter=MeterProvider(metric_readers=[metrics]).get_meter("test"),
            tracer=tracing.get_tracer("test"),
        ),
    )
    return _Served(access, app, registry, retrieval, records, metrics, spans)


def _bearer(token: str) -> str:
    return f"Bearer {token}"


def _tool_call_points(metrics: InMemoryMetricReader) -> list[tuple[dict[str, str], int]]:
    """Return every tool-call point as its whole set of labels and its count."""
    data = metrics.get_metrics_data()
    return [
        ({key: str(value) for key, value in (point.attributes or {}).items()}, int(point.value))
        for resource in (data.resource_metrics if data is not None else ())
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == TOOL_CALLS
        for point in metric.data.data_points
    ]


def _tool_calls(metrics: InMemoryMetricReader, *labels: str) -> dict[tuple[str, ...], int]:
    """Return the tool-call counts summed by the given labels, by tool and status if none."""
    keys = labels or ("tool", "status")
    counts: Counter[tuple[str, ...]] = Counter()
    for attributes, count in _tool_call_points(metrics):
        counts[tuple(attributes[key] for key in keys)] += count
    return dict(counts)


async def _playground(
    app: object, token: str, name: str, arguments: Mapping[str, object]
) -> httpx.Response:
    """Call one tool through the Tool Playground route."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url=BASE_URL,
    ) as http:
        return await http.post(
            CALL_ROUTE,
            headers={"Authorization": _bearer(token)},
            json={"name": name, "arguments": dict(arguments)},
        )


def _text(result: CallToolResult) -> str:
    """Return the text of a tool call's one content block."""
    [block] = result.content
    assert isinstance(block, TextContent)
    return block.text


def _decided(record: DecisionRecord) -> tuple[object, ...]:
    """Return how a record reached its decision: transport, operation, decision, key, tenant."""
    return (record.transport, record.operation, record.decision, record.key_id, record.tenant_id)


@dataclass(frozen=True)
class _Call:
    """One MCP tool call and the record it must leave.

    Attributes:
        token: Which bearer the call presents: a canary key name, or ``OWNER_TOKEN``.
        arguments: The ``vector_search`` arguments.
        decision: The decision the record carries.
        identified: Whether the record carries hr.user's key.
        tenant_id: The tenant the record carries.
        failure: What the retrieval raises inside the tool, if anything.
        store_down: Whether the permission store fails before the key is ever resolved.
    """

    token: str
    arguments: Mapping[str, object]
    decision: AccessDecision
    identified: bool
    tenant_id: str | None
    failure: Exception | None = None
    store_down: bool = False


CALLS = {
    "allowed": _Call(
        "hr.user", SEARCH, AccessDecision.ALLOWED, identified=True, tenant_id=TENANT_A
    ),
    "not_found": _Call(
        "hr.user",
        {**SEARCH, "tenant_id": TENANT_B},
        AccessDecision.NOT_FOUND,
        identified=True,
        tenant_id=None,
    ),
    "forbidden": _Call(
        "hr.user",
        SEARCH,
        AccessDecision.FORBIDDEN,
        identified=True,
        tenant_id=TENANT_A,
        failure=GraphSearchClosedError("graph search is closed"),
    ),
    "unavailable": _Call(
        "hr.user",
        SEARCH,
        AccessDecision.UNAVAILABLE,
        identified=False,
        tenant_id=None,
        store_down=True,
    ),
    "unauthenticated": _Call(
        OWNER_TOKEN, SEARCH, AccessDecision.UNAUTHENTICATED, identified=False, tenant_id=None
    ),
}


@pytest.mark.unit
@pytest.mark.parametrize("call", list(CALLS.values()), ids=list(CALLS))
async def test_each_tool_call_leaves_exactly_one_record(call: _Call) -> None:
    """A tool call over MCP leaves one record of its transport, tool, decision, key and tenant.

    A forbidden refusal raised inside the tool decides the record, as one from the access
    check does. A key whose permissions cannot be read, and the owner token, are refused
    while the caller is resolved, so their records carry no key.

    Kills: the scope opened only in the registry, which leaves the store outage and the
    owner token with no record; a second record from the registry's own scope; the caller's
    refusal turned into the client's error before the scope saw it, which records the owner
    token as ``unavailable`` rather than ``unauthenticated``; no scope in the registry, which
    leaves a refusal from the access check or the tool unnoted, so it reads as ``allowed``.
    """
    served = _served()
    served.retrieval.failure = call.failure
    served.access.store.fail = call.store_down
    token = served.access.keys.get(call.token, call.token)

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        async with mcp_client(served.app, _bearer(token)) as client:
            await client.call_tool(SEARCH_TOOL, dict(call.arguments), raise_on_error=False)

    [record] = served.records.records
    key_id = served.access.store.key_id("hr.user") if call.identified else None
    assert _decided(record) == (Transport.MCP, SEARCH_TOOL, call.decision, key_id, call.tenant_id)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("route", "token", "status"),
    [
        pytest.param("mcp", "hr.user", "error", id="outage-mcp"),
        pytest.param("mcp", OWNER_TOKEN, "refused", id="no_caller-mcp"),
        pytest.param("playground", "hr.user", "error", id="outage-playground"),
    ],
)
async def test_a_refusal_before_the_tool_runs_is_counted_as_a_tool_call(
    route: str, token: str, status: str
) -> None:
    """A call refused while its caller is resolved is counted under its tool's name.

    A permission outage counts as an error, which the MCP error alert watches, and a token
    without a caller counts as refused. The outage hits a key that was never resolved, so
    the store is down from the first request. The point's labels are exactly the tool, the
    status and tenant ``none``: the error alert counts a server error by the absence of
    ``error_code``, and the call names a tenant it never reached.

    Kills: a refusal before the tool runs left uncounted, which hides a permission outage
    from the MCP error alert on the transport or the playground; every such refusal counted
    as an error, which pages on-call for a client with a bad key; the refusal labelled with
    the call's ``tenant_id`` argument, which lets a client add series; an ``error_code`` on
    the outage point, which the error alert would no longer count.
    """
    served = _served()
    served.access.store.fail = token != OWNER_TOKEN
    bearer = served.access.keys.get(token, token)
    arguments = {**SEARCH, "tenant_id": TENANT_B}

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        if route == "mcp":
            async with mcp_client(served.app, _bearer(bearer)) as client:
                with pytest.raises(ToolError):
                    await client.call_tool(SEARCH_TOOL, arguments)
        else:
            response = await _playground(served.app, bearer, SEARCH_TOOL, arguments)
            assert response.status_code == 503

    assert _tool_call_points(served.metrics) == [
        ({"tool": SEARCH_TOOL, "tenant": "none", "status": status}, 1)
    ]
    assert served.retrieval.requests == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("token", "status", "counted"),
    [
        pytest.param(OWNER_TOKEN, 403, "refused", id="owner_token"),
        pytest.param("hr.user", 503, "error", id="outage"),
    ],
)
async def test_a_tool_name_typed_on_the_playground_stays_out_of_labels_and_spans(
    token: str, status: int, counted: str
) -> None:
    """A made-up name refused while the caller is resolved is counted and traced as unknown.

    The playground reads the name from the request body, and only the MCP transport checks
    names against the served tools. The owner token has no caller, and during a permission
    outage any well-formed key is refused before its caller is known.

    Kills: the refusal labelled with the raw name, which puts the caller's text into the
    ``tool`` label and the span's name and lets any caller add series.
    """
    served = _served()
    served.access.store.fail = token != OWNER_TOKEN
    bearer = served.access.keys.get(token, token)

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        response = await _playground(served.app, bearer, TYPED_TOOL, SEARCH)

    assert response.status_code == status
    assert _tool_calls(served.metrics) == {(UNKNOWN_TOOL, counted): 1}
    [span] = served.spans.get_finished_spans()
    assert span.name == f"mcp.tool.{UNKNOWN_TOOL}"
    traced = repr((span.name, dict(span.attributes or {}), span.events, span.status.description))
    assert TYPED_TOOL not in traced


@pytest.mark.unit
async def test_the_tool_span_carries_the_tenant_its_call_reached() -> None:
    """A tool's span carries the tenant the call read, and none when it read no tenant.

    hr.user's search reads its own tenant. ``whoami`` reads no tenant's data. A call refused
    while its caller is resolved reached no tenant, even when it names one.

    Kills: the span's tenant taken from the tenant the span opened with, which gives
    ``whoami`` the caller's tenant; the tenant of a call refused while its caller is
    resolved taken from the call's ``tenant_id`` argument.
    """
    served = _served()

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        async with mcp_client(served.app, _bearer(served.access.keys["hr.user"])) as client:
            await client.call_tool(SEARCH_TOOL, SEARCH)
            await client.call_tool(WHOAMI_TOOL, {})
        served.access.store.fail = True
        async with mcp_client(served.app, _bearer(served.access.keys["eng.user"])) as client:
            with pytest.raises(ToolError):
                await client.call_tool(SEARCH_TOOL, {**SEARCH, "tenant_id": TENANT_B})

    assert [
        (span.name, (span.attributes or {}).get(TENANT_ATTRIBUTE))
        for span in served.spans.get_finished_spans()
    ] == [
        (f"mcp.tool.{SEARCH_TOOL}", TENANT_A),
        (f"mcp.tool.{WHOAMI_TOOL}", None),
        (f"mcp.tool.{SEARCH_TOOL}", None),
    ]


class _AuditDownError(OSError):
    """An audit trail that cannot be written."""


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
        """Fail to record the attempt."""
        del tool, arguments, principal_id, tenant_id
        raise _AuditDownError


@pytest.mark.unit
@pytest.mark.parametrize("route", ["mcp", "playground"])
async def test_an_audit_that_cannot_be_written_still_counts_the_outage(route: str) -> None:
    """A permission outage is counted as an error even when its audit write fails.

    The audit failure still propagates. The MCP client gets an error, and the playground's
    request raises it.

    Kills: the refusal audited before it is counted, so an audit trail that cannot be
    written hides the outage from the MCP error alert.
    """
    served = _served()
    served.registry.audit = _UnwritableAudit()
    served.access.store.fail = True
    key = served.access.keys["hr.user"]

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        if route == "mcp":
            async with mcp_client(served.app, _bearer(key)) as client:
                with pytest.raises(ToolError):
                    await client.call_tool(SEARCH_TOOL, SEARCH)
        else:
            with pytest.raises(_AuditDownError):
                await _playground(served.app, key, SEARCH_TOOL, SEARCH)

    assert _tool_calls(served.metrics) == {(SEARCH_TOOL, "error"): 1}


class _UnclosableAudit(McpAuditLog):
    """An audit trail that records each attempt but fails to record how it ended."""

    def finish(self, *_: object, **__: object) -> None:
        """Fail to record how the attempt ended, whatever ``McpAuditLog.finish`` is given."""
        raise _AuditDownError


@pytest.mark.unit
@pytest.mark.parametrize(
    ("audit", "call"),
    [
        pytest.param(_UnwritableAudit, CALLS["not_found"], id="not_found-audit_start_fails"),
        pytest.param(_UnclosableAudit, CALLS["forbidden"], id="forbidden-audit_finish_fails"),
    ],
)
async def test_a_refusal_whose_audit_write_fails_is_recorded_as_the_refusal(
    audit: type[McpAuditLog], call: _Call
) -> None:
    """A refused call keeps its refusal on the record even when its audit write fails.

    hr.user naming another tenant is refused by the access check, whose audit line cannot be
    started. A forbidden refusal raised inside the tool reaches an audit line that cannot be
    closed. The audit failure still reaches the client as an error.

    Kills: the access check's refusal audited before it is noted, so the audit failure
    replaces it and a refused cross-tenant call is recorded as ``allowed``; the tool's
    refusal audited before it is noted, so the audit failure replaces it and the refused call
    is recorded as ``allowed``.
    """
    served = _served()
    served.registry.audit = audit()
    served.retrieval.failure = call.failure

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        async with mcp_client(served.app, _bearer(served.access.keys[call.token])) as client:
            result = await client.call_tool(SEARCH_TOOL, dict(call.arguments), raise_on_error=False)

    assert result.is_error
    [record] = served.records.records
    key_id = served.access.store.key_id(call.token)
    assert _decided(record) == (Transport.MCP, SEARCH_TOOL, call.decision, key_id, call.tenant_id)


@pytest.mark.unit
async def test_an_unknown_tool_whose_audit_cannot_be_written_is_still_counted() -> None:
    """A made-up tool name is counted as refused under ``unknown`` when its audit write fails.

    The audit failure still propagates to the caller.

    Kills: the unknown name audited before it is counted, so an audit trail that cannot be
    written leaves the refused call uncounted.
    """
    served = _served()
    served.registry.audit = _UnwritableAudit()
    caller = await served.access.service.context_for_key(served.access.keys["hr.user"])

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        with pytest.raises(_AuditDownError):
            await served.registry.call_tool(MADE_UP_TOOL, SEARCH, caller=caller)

    assert _tool_calls(served.metrics) == {(UNKNOWN_TOOL, "refused"): 1}


@pytest.mark.unit
@pytest.mark.parametrize(
    "arguments",
    [
        {**SEARCH, "project_ids": []},
        {**SEARCH, "no_such_argument": 1},
        {**SEARCH, "lane": "sparse", "score_threshold": 0.5},
    ],
    ids=["narrowing", "schema", "refused_by_the_tool"],
)
async def test_refused_arguments_are_not_recorded_as_allowed(
    arguments: dict[str, object],
) -> None:
    """Kills: a call refused for its arguments recorded as ``allowed``, wherever it is refused."""
    served = _served()

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        await _playground(served.app, served.access.keys["hr.user"], SEARCH_TOOL, arguments)

    [record] = served.records.records
    assert record.decision is AccessDecision.INVALID_REQUEST
    assert record.key_id == served.access.store.key_id("hr.user")


@pytest.mark.unit
async def test_a_disabled_tool_is_not_recorded_as_allowed(tmp_path: Path) -> None:
    """Kills: a call of a tool the operator turned off recorded as ``allowed``."""
    access = canary_access()
    records = RecordingAccessTelemetry()
    _, registry = served_app(access, access_telemetry=records)
    registry.configuration = McpConfigurationStore(
        path=tmp_path / "mcp.yaml",
        configuration=McpConfiguration.model_validate({"tools": {SEARCH_TOOL: {"enabled": False}}}),
        specs=[tool.spec for tool in registry.tools or ()],
        audit=McpAuditLog(),
        environment={},
    )
    caller = await access.service.context_for_key(access.keys["hr.user"])

    with pytest.raises(PermissionError, match="disabled"):
        await registry.call_tool(SEARCH_TOOL, dict(SEARCH), caller=caller)

    assert [record.decision for record in records.records] == [AccessDecision.INVALID_REQUEST]


@pytest.mark.unit
async def test_whoami_is_one_allowed_record() -> None:
    """A ``whoami`` call checks no tenant's data and still leaves one allowed record of its key.

    Non-security: it pins the caller noted by the registry for a tool that never asks the
    access service.
    """
    served = _served()

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        async with mcp_client(served.app, _bearer(served.access.keys["hr.user"])) as client:
            await client.call_tool(WHOAMI_TOOL, {})

    [record] = served.records.records
    key_id = served.access.store.key_id("hr.user")
    assert _decided(record) == (Transport.MCP, WHOAMI_TOOL, AccessDecision.ALLOWED, key_id, None)


@pytest.mark.unit
async def test_playground_call_leaves_one_record() -> None:
    """A playground call leaves one MCP record named after its tool, with the caller's key.

    Kills: the scope opened only by the MCP transport's handler, which leaves every
    playground call with no record.
    """
    served = _served()

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        response = await _playground(served.app, served.access.keys["hr.user"], SEARCH_TOOL, SEARCH)

    assert response.status_code == 200, response.text
    [record] = served.records.records
    key_id = served.access.store.key_id("hr.user")
    assert _decided(record) == (
        Transport.MCP,
        SEARCH_TOOL,
        AccessDecision.ALLOWED,
        key_id,
        TENANT_A,
    )


@pytest.mark.unit
async def test_unknown_and_closed_tools_leave_no_record() -> None:
    """A made-up name and a tool closed under ACL leave no record, and still leave a trail.

    The names are sent to the registry, the playground and ``/mcp`` with a valid key. Each
    call is counted as refused under the caller's own tenant and audited under the caller.

    Kills: the scope opened before the name is checked, which lets a client inflate the
    decision counts with made-up names; a name FastMCP refuses before the registry sees it,
    which hides a caller probing ``/mcp``; and the call labelled with the tenant it names.
    """
    access = canary_access()
    records = RecordingAccessTelemetry()
    metrics = InMemoryMetricReader()
    app, registry = served_app(
        access,
        access_telemetry=records,
        telemetry=McpTelemetry(meter=MeterProvider(metric_readers=[metrics]).get_meter("test")),
    )
    caller = await access.service.context_for_key(access.keys["hr.user"])
    statuses = []
    texts = []

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        for name in (MADE_UP_TOOL, CLOSED_TOOL):
            with pytest.raises(ValueError, match="Unknown MCP tool"):
                await registry.call_tool(name, SEARCH, caller=caller)
            response = await _playground(app, access.keys["hr.user"], name, SEARCH)
            statuses.append(response.status_code)
            async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
                refused = await client.call_tool(
                    name, {**SEARCH, "tenant_id": TENANT_B}, raise_on_error=False
                )
            texts.append(_text(refused))

    assert statuses == [422, 422]
    assert texts == [f"Unknown tool: {name!r}" for name in (MADE_UP_TOOL, CLOSED_TOOL)]
    assert records.records == []
    assert _tool_calls(metrics, "tool", "status", "tenant") == {
        (UNKNOWN_TOOL, "refused", TENANT_A): 6
    }
    assert [
        (entry["tool"], entry["principal_id"], entry.get("error_type"))
        for entry in registry.audit.entries
    ] == [
        (name, caller.caller.principal_id, error)
        for name in (MADE_UP_TOOL, CLOSED_TOOL)
        for error in (None, "ValueError") * 3
    ]


@pytest.mark.unit
async def test_a_tool_name_typed_during_an_outage_is_recorded_as_unknown() -> None:
    """A made-up name on ``/mcp`` whose caller cannot be resolved is an ``unknown`` outage.

    Kills: the typed name used as the record's operation, which lets a caller add series;
    and an unresolved caller told which names are served.
    """
    served = _served()
    served.access.store.fail = True

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        async with mcp_client(served.app, _bearer(served.access.keys["hr.user"])) as client:
            refused = await client.call_tool(TYPED_TOOL, SEARCH, raise_on_error=False)

    assert _text(refused) == "unavailable: permissions could not be read; retry later"
    [record] = served.records.records
    assert _decided(record) == (
        Transport.MCP,
        UNKNOWN_TOOL,
        AccessDecision.UNAVAILABLE,
        None,
        None,
    )
    assert _tool_calls(served.metrics) == {(UNKNOWN_TOOL, "error"): 1}


class _FailingTool(RecordingTool):
    """The recording probe, whose every call raises ``failure``.

    Args:
        failure: The error to raise.
    """

    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self._failure = failure

    async def call(self, *_: object, **__: object) -> dict[str, object]:
        """Raise the failure, whatever the probe is given."""
        raise self._failure


@pytest.mark.unit
@pytest.mark.parametrize(
    ("failure", "text"),
    [
        (RuntimeError(SERVER_DETAIL), f"Error calling tool '{RECORDING_PROBE}'"),
        (
            HarborAuthorizationUnavailableError(SERVER_DETAIL),
            "unavailable: permissions could not be read; retry later",
        ),
    ],
    ids=["failure", "refusal"],
)
async def test_an_errors_own_text_reaches_no_client_log_or_span(
    failure: Exception, text: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A tool's error reaches the client as a fixed text, and its message goes nowhere.

    The log still names the error's type and where it was raised.

    Kills: the error left as the cause of the one FastMCP sees, whose message FastMCP writes
    to its log and its span, where the collector does not filter it.
    """
    access = canary_access()
    app, _ = served_app(access, tools=[_FailingTool(failure)])
    spans = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(spans))

    async with app.router.lifespan_context(app):
        with fastmcp_spans_on(tracing.get_tracer("test")):
            async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
                failed = await client.call_tool(RECORDING_PROBE, {}, raise_on_error=False)

    written = span_texts(spans.get_finished_spans())
    assert _text(failed) == text
    assert any(f"tools/call {RECORDING_PROBE}" in span for span in written)
    assert SERVER_DETAIL not in "".join((*written, caplog.text))
    if isinstance(failure, RuntimeError):
        assert "failed with RuntimeError" in caplog.text
        assert Path(__file__).name in caplog.text


class _BrokenInstrument:
    """A metric instrument that cannot be written."""

    def add(self, *_: object) -> None:
        """Fail to count."""
        raise _SinkDownError

    record = add


class _BrokenMeter(NoOpMeter):
    """A meter whose every counter and histogram is broken."""

    def create_counter(self, *_: object, **__: object) -> _BrokenInstrument:  # type: ignore[override]
        """Return a counter that cannot count."""
        return _BrokenInstrument()

    create_histogram = create_counter  # type: ignore[assignment]


@pytest.mark.unit
async def test_failing_tool_call_metrics_leave_answers_and_the_audit_trail_unchanged() -> None:
    """A served call, a refusal and an outage end as they would with working metrics.

    Kills: an instrument's failure raised out of the call, which replaces the refusal's text
    and skips its audit line.
    """
    served = _served()
    served.registry.telemetry = McpTelemetry(meter=_BrokenMeter("broken"))

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        async with mcp_client(served.app, _bearer(served.access.keys["hr.user"])) as client:
            found = await client.call_tool(SEARCH_TOOL, SEARCH)
            refused = await client.call_tool(
                SEARCH_TOOL, {**SEARCH, "tenant_id": TENANT_B}, raise_on_error=False
            )
        served.access.store.fail = True
        async with mcp_client(served.app, _bearer(served.access.keys["eng.user"])) as client:
            unavailable = await client.call_tool(SEARCH_TOOL, SEARCH, raise_on_error=False)

    assert not found.is_error
    assert _text(refused) == "not_found: not found"
    assert _text(unavailable) == "unavailable: permissions could not be read; retry later"
    assert [
        entry.get("error_type", entry.get("outcome")) for entry in served.registry.audit.entries
    ] == [
        None,
        "success",
        None,
        "HarborNotFoundError",
        None,
        "HarborAuthorizationUnavailableError",
    ]


@pytest.mark.unit
async def test_a_caller_refused_outside_a_scope_leaves_one_record() -> None:
    """The playground route opens no scope, and its refusal is recorded all the same.

    Kills: the refusal noted on no scope, so a permission outage there leaves no record.
    """
    records = RecordingAccessTelemetry()
    registry = McpServer(
        tools=[VectorSearchTool(reader=RecordingRetrieval())],
        audit=McpAuditLog(),
        access_telemetry=records,
    )

    await registry.refuse_unresolved_caller(
        SEARCH_TOOL, SEARCH, HarborAuthorizationUnavailableError("down")
    )

    [record] = records.records
    assert (record.transport, record.operation, record.decision) == (
        Transport.MCP,
        SEARCH_TOOL,
        AccessDecision.UNAVAILABLE,
    )


@pytest.mark.unit
async def test_trusted_in_process_context_leaves_no_record() -> None:
    """A call under a trusted in-process context runs, and leaves no record.

    Non-security: such a call has no key, so it is not an access decision.
    """
    records = RecordingAccessTelemetry()
    registry = McpServer(
        tools=[VectorSearchTool(reader=RecordingRetrieval())],
        audit=McpAuditLog(),
        access_telemetry=records,
    )

    result = await registry.call_tool(SEARCH_TOOL, SEARCH, context=reader_context(TENANT_A))

    assert result["results"] == []
    assert records.records == []


@pytest.mark.unit
async def test_a_call_is_labelled_with_the_tenant_its_access_check_reached() -> None:
    """A tool call's metrics carry the tenant its access check reached, never a named one.

    A search hr.user makes in its own tenant carries that tenant. A search naming a tenant
    outside the grants is refused and carries hr.user's own tenant. ``whoami`` reads no
    tenant's data and carries none.

    Kills: the label taken from the call's ``tenant_id`` argument, which lets any caller
    add metric series and puts a tenant it was refused into the call's trace; ``whoami``
    labelled with the caller's own tenant, which the call's span opened with.
    """
    served = _served()

    async with served.app.router.lifespan_context(served.app):  # type: ignore[attr-defined]
        async with mcp_client(served.app, _bearer(served.access.keys["hr.user"])) as client:
            await client.call_tool(SEARCH_TOOL, SEARCH)
            await client.call_tool(
                SEARCH_TOOL, {**SEARCH, "tenant_id": TENANT_B}, raise_on_error=False
            )
            await client.call_tool(WHOAMI_TOOL, {})

    assert _tool_calls(served.metrics, "tool", "status", "tenant") == {
        (SEARCH_TOOL, "ok", TENANT_A): 1,
        (SEARCH_TOOL, "refused", TENANT_A): 1,
        (WHOAMI_TOOL, "ok", "none"): 1,
    }


class _SinkDownError(RuntimeError):
    """A telemetry sink that cannot be written."""


class _FailingAccessTelemetry(RecordingAccessTelemetry):
    """Access telemetry whose every method raises ``_SinkDownError``."""

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Fail to take the key ID."""
        raise _SinkDownError(key_id)

    def record_decision(self, record: DecisionRecord) -> None:
        """Fail to take the record."""
        raise _SinkDownError(record.operation)


@pytest.mark.unit
async def test_a_failing_access_telemetry_leaves_every_answer_unchanged() -> None:
    """With every access telemetry call failing, each call answers as it does without them.

    hr.user's search succeeds, its search of another tenant is refused as not found, and the
    owner token is refused as unauthenticated.

    Kills: the registry reporting the caller to the telemetry directly rather than through
    the scope, whose guard logs a failed recording and lets the call carry on.
    """
    access = canary_access()
    app, _ = served_app(
        access,
        tools=[VectorSearchTool(reader=RecordingRetrieval())],
        owner_token=OWNER_TOKEN,
        access_telemetry=_FailingAccessTelemetry(),
    )
    answers = []

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            for arguments in (SEARCH, {**SEARCH, "tenant_id": TENANT_B}):
                result = await client.call_tool(SEARCH_TOOL, arguments, raise_on_error=False)
                answers.append((result.is_error, _text(result)))
        async with mcp_client(app, _bearer(OWNER_TOKEN)) as client:
            result = await client.call_tool(SEARCH_TOOL, SEARCH, raise_on_error=False)
            answers.append((result.is_error, _text(result)))

    assert answers[1:] == [
        (True, "not_found: not found"),
        (True, "unauthenticated: invalid API key"),
    ]
    assert answers[0][0] is False


@pytest.mark.unit
async def test_key_id_lands_on_the_tool_span() -> None:
    """The finished ``mcp.tool.vector_search`` span carries the caller's key ID.

    Kills: the caller noted outside the tool's span, so the key ID lands on a span that is
    never recorded.
    """
    access = canary_access()
    spans = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(spans))
    app, _ = served_app(
        access,
        tools=[VectorSearchTool(reader=RecordingRetrieval())],
        access_telemetry=RuntimeAccessTelemetry(meter=MeterProvider().get_meter("test")),
        telemetry=McpTelemetry(
            meter=MeterProvider().get_meter("test"), tracer=tracing.get_tracer("test")
        ),
    )

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            await client.call_tool(SEARCH_TOOL, SEARCH)

    [span] = [span for span in spans.get_finished_spans() if span.name == f"mcp.tool.{SEARCH_TOOL}"]
    assert span.attributes is not None
    assert span.attributes[KEY_ID_ATTRIBUTE] == access.store.key_id("hr.user")


async def _world_record(
    world: CanarySearchWorld,
    key_name: str,
    tool: str,
    arguments: Mapping[str, object],
) -> DecisionRecord:
    """Call ``tool`` once as ``key_name`` over the canary world and return its one record."""
    records = RecordingAccessTelemetry()
    app, _ = served_world(world, access_telemetry=records)
    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(world.keys[key_name])) as client:
            await client.call_tool(tool, dict(arguments))
    [record] = records.records
    return record


async def test_search_drops_reach_the_mcp_record(world: CanarySearchWorld) -> None:
    """hr.user's search for the superseded EMPLOYEES text leaves its one drop on the call's record.

    Kills: the tool run outside the call's scope, so the search's final check notes its
    drops on no record.
    """
    record = await _world_record(world, "hr.user", SEARCH_TOOL, {"query": STALE_EMPLOYEES_TOKEN})

    assert record.decision is AccessDecision.ALLOWED
    assert record.dropped == {DropReason.NOT_ACTIVE: 1}


async def test_a_read_by_id_outside_the_grants_is_allowed_and_drops_nothing(
    world: CanarySearchWorld,
) -> None:
    """eng.user reading the EMPLOYEES chunk by ID leaves an allowed record with no drop counted.

    The chunk answers as unavailable, exactly as a missing one, so the record cannot tell
    the two apart either. Only a search's drops feed the drift counts.

    Kills: a read by ID that adds its out-of-grant item to the record's drops, which lets
    any caller raise the drift alert by asking for a foreign chunk ID.
    """
    record = await _world_record(
        world, "eng.user", EVIDENCE_TOOL, {"items": [{"chunk_id": EMPLOYEES_CHUNK_ID}]}
    )

    assert record.decision is AccessDecision.ALLOWED
    assert record.key_id == world.store.key_id("eng.user")
    assert record.dropped == {}
    assert (record.candidates_before_count, record.candidates_after_count) == (0, 0)
