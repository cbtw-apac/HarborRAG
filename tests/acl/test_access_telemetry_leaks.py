"""Access telemetry carries IDs and counts only: no canary text, key or e-mail reaches it.

One canary world is served over HTTP and MCP, with the runtime access telemetry and the MCP
telemetry on a test meter and a test tracer. The test makes the requests that end in each
access decision, refusals made while the caller is resolved included. Every corpus key then
searches every canary token on both surfaces and asks who it is. Every record the
``harborrag`` logger passes, which is what the log exporter sends, every finished span and
every metric point are then searched for the canary tokens, the raw keys and their secret
parts, the owner token and the keys' e-mail addresses. Every key is synthetic, and a
failure names a leaked value without printing it.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import NoReturn

import httpx
import pytest
from acl_support import (
    BASE_URL,
    CanaryWorld,
    ManualClock,
    explorer_app,
    fastmcp_spans_on,
    mcp_client,
    served_world,
    span_texts,
)
from app_test_access import bearer, canary_client
from opentelemetry import trace
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.applications import Starlette

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.ports.access import PermissionReader
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    TENANT_B,
    canary_source_id,
)
from harborrag_engine.security import (
    AccessDecision,
    AccessService,
    AccessServiceOptions,
    DecisionRecord,
    DropReason,
    Transport,
)
from harborrag_engine.security.access_service import MAX_CACHE_TTL
from harborrag_mcp_server.server.server import McpServer
from harborrag_runtime.observability import http_tracing
from harborrag_runtime.observability.access_telemetry import RuntimeAccessTelemetry
from harborrag_runtime.observability.export import TracebackFreeFilter
from harborrag_runtime.observability.mcp_telemetry import McpTelemetry, shared_mcp_telemetry
from harborrag_runtime.retrieval.facades import KnowledgeFacade
from harborrag_runtime.testing.acl_world import KEY_ENVIRONMENT, STALE_EMPLOYEES_TOKEN
from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRuntime

from .parity_worlds import InProcessWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

ROOT_LOGGER = "harborrag"
"""The logger the log exporter is attached to; third-party loggers reach the console only."""
SEARCH_PATH = "/v1/search"
ME_PATH = "/v1/me"
PLAYGROUND_PATH = "/api/tools/call"
SEARCH_TOOL = "vector_search"
WHOAMI_TOOL = "whoami"
EXPLORER_SEARCH = "explorer_search"
CATALOG_PATH = "/api/tools"
DECISION_EVENT = "access.decision"
SEARCH_SPANS = {f"POST {SEARCH_PATH}", f"mcp.tool.{SEARCH_TOOL}"}
"""The span each surface opens for a search: the HTTP server's and the MCP tool call's."""
KEY_NAMES = tuple(key.name for key in CANARY_CORPUS.keys)
CANARY_TOKENS = tuple(sorted(source.canary for source in CANARY_CORPUS.sources))
"""The canary token of every corpus source, each searched by every key on both surfaces."""
OWNER_TOKEN = secrets.token_urlsafe(32)
"""The static owner token served beside the keys; it has no caller."""
TYPED_TOOL = "CANARY-TYPED-TOOL"
"""A tool name a caller types into the playground, shaped like a canary token."""
OUTAGE_DETAIL = "CANARY-OUTAGE-DETAIL"
"""Text the permission store's outage error carries, which no telemetry may repeat."""
STORE_READS = ("load_key", "caller_grants", "locate", "document_facts")
"""Every read of the permission store port."""
HTTP_FACET_FILTER = {"and": [{"field": "facet.skill", "op": "eq", "value": "python"}]}
"""A filter on a graph facet, which needs the closed graph search."""
MCP_FACET_FILTER = {"facet.status": "open"}


class _ExportedRecords(logging.Handler):
    """Keep each record in ``records`` as the log exporter receives it, without a traceback."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []
        self.addFilter(TracebackFreeFilter())

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record."""
        self.records.append(record)


class _KeptDecisions(RuntimeAccessTelemetry):
    """Runtime access telemetry that also keeps each decision record it exports in ``records``.

    Args:
        meter: Meter for the access instruments.
    """

    def __init__(self, *, meter: Meter) -> None:
        super().__init__(meter=meter)
        self.records: list[DecisionRecord] = []

    def record_decision(self, record: DecisionRecord) -> None:
        """Keep the record, then export it as the runtime telemetry does."""
        self.records.append(record)
        super().record_decision(record)


@dataclass(frozen=True)
class _Tracing:
    """The test's tracer and the spans its provider finished.

    Attributes:
        tracer: The test tracer.
        spans: Every span the test tracer's provider finished.
    """

    tracer: trace.Tracer
    spans: InMemorySpanExporter


class _HttpTracingLookup:
    """Answer the one OpenTelemetry lookup ``http_tracing`` makes from the test's provider.

    Args:
        provider: The test's tracer provider.
    """

    def __init__(self, provider: TracerProvider) -> None:
        self._provider = provider

    def get_tracer(self, name: str) -> trace.Tracer:
        """Return the test provider's tracer called ``name``."""
        return self._provider.get_tracer(name)


@dataclass(frozen=True)
class _Capture:
    """What the served world's telemetry wrote, and the telemetry that wrote it.

    Attributes:
        access: The runtime access telemetry both transports and the key check use.
        mcp: The MCP tool-call telemetry.
        metrics: The reader of every point both telemetries recorded.
        spans: The tool-call spans and the HTTP server spans.
    """

    access: _KeptDecisions
    mcp: McpTelemetry
    metrics: InMemoryMetricReader
    spans: InMemorySpanExporter


@dataclass(frozen=True)
class _Guarded:
    """A canary world served through another access service, with the world's own readers.

    Attributes:
        world: The world whose readers and final check are served.
        access: The access service of the key check and the access check.
    """

    world: CanaryWorld
    access: AccessService

    @property
    def knowledge(self) -> KnowledgeFacade:
        """The world's knowledge facade."""
        return self.world.knowledge

    def runtime(self, chat: FakeChatFacade) -> FakeRuntime:
        """Return the world's runtime handle."""
        return self.world.runtime(chat)


@dataclass
class _Surfaces:
    """One canary world served over HTTP and over MCP, and the playground's answers.

    Attributes:
        keys: The raw key of each corpus key; left out of the repr.
        http: A client of the app over the world.
        mcp_app: The MCP server over the world, with the playground beside it.
        registry: The registry ``mcp_app`` serves.
        capture: Where both transports write their telemetry.
        statuses: The HTTP status of every playground call, in order.
    """

    keys: Mapping[str, str] = field(repr=False)
    http: httpx.AsyncClient
    mcp_app: Starlette
    registry: McpServer
    capture: _Capture
    statuses: list[int] = field(default_factory=list)

    async def search(self, key_name: str, body: Mapping[str, object]) -> None:
        """Search over ``POST /v1/search`` as ``key_name``."""
        await self.http.post(SEARCH_PATH, json=dict(body), headers=bearer(self.keys[key_name]))

    async def tool(self, key_name: str, name: str, arguments: Mapping[str, object]) -> None:
        """Call one MCP tool as ``key_name`` in a session of its own."""
        async with mcp_client(self.mcp_app, f"Bearer {self.keys[key_name]}") as session:
            await session.call_tool(name, dict(arguments), raise_on_error=False)

    async def playground(self, token: str, name: str, arguments: Mapping[str, object]) -> None:
        """Call one tool through the Tool Playground route, keeping the status."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.mcp_app), base_url=BASE_URL
        ) as client:
            response = await client.post(
                PLAYGROUND_PATH,
                headers={"Authorization": f"Bearer {token}"},
                json={"name": name, "arguments": dict(arguments)},
            )
        self.statuses.append(response.status_code)

    async def catalog(self, key_name: str, tenant_id: str) -> int:
        """List the tools of ``tenant_id`` over ``GET /api/tools`` and return the status."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.mcp_app), base_url=BASE_URL
        ) as client:
            response = await client.get(
                CATALOG_PATH, headers=bearer(self.keys[key_name]), params={"tenant_id": tenant_id}
            )
        return response.status_code

    async def decided(self, call: Awaitable[None]) -> list[DecisionRecord]:
        """Run ``call`` and return the decision records it left."""
        before = len(self.capture.access.records)
        await call
        return self.capture.access.records[before:]


@pytest.fixture
def harborrag_logs(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[logging.LogRecord]]:
    """Capture every record the ``harborrag`` logger passes at DEBUG, as the exporter gets it.

    The exporter's handler sits on that logger and drops tracebacks, which only the console
    prints, so the capture does the same. The app's start-up turns propagation off on the
    logger and sets its level from ``HARBORRAG_LOG_LEVEL``.
    """
    monkeypatch.setenv("HARBORRAG_LOG_LEVEL", "DEBUG")
    logger = logging.getLogger(ROOT_LOGGER)
    level, propagate = logger.level, logger.propagate
    exported = _ExportedRecords()
    logger.setLevel(logging.DEBUG)
    logger.addHandler(exported)
    try:
        yield exported.records
    finally:
        logger.removeHandler(exported)
        logger.setLevel(level)
        logger.propagate = propagate


@pytest.fixture
def traced() -> Iterator[_Tracing]:
    """Yield the test tracer, which the HTTP and FastMCP spans use too, for this test only.

    ``http_tracing`` and FastMCP look their tracer up on each request, so only those two
    lookups are pointed at the test's provider, and every other tracer stays on the global
    provider.
    The process's shared MCP telemetry is dropped first, so the one the served app builds
    is built during the test. Once the patch is undone, the module's lookup must be the
    OpenTelemetry API again, and a span the shared MCP telemetry opens must not reach the
    test's spans.
    """
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    shared_mcp_telemetry.cache_clear()
    tracer = provider.get_tracer("test")
    with pytest.MonkeyPatch.context() as patch, fastmcp_spans_on(tracer):
        patch.setattr(http_tracing, "trace", _HttpTracingLookup(provider))
        yield _Tracing(tracer, spans)
    finished = len(spans.get_finished_spans())
    with shared_mcp_telemetry().tool_call("after_the_test", tenant_id=None):
        pass
    assert http_tracing.trace is trace
    assert len(spans.get_finished_spans()) == finished


def _capture(traced: _Tracing) -> _Capture:
    """Build the test meter, and the access and MCP telemetry on it and the test tracer."""
    metrics = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[metrics]).get_meter("test")
    return _Capture(
        access=_KeptDecisions(meter=meter),
        mcp=McpTelemetry(meter=meter, tracer=traced.tracer),
        metrics=metrics,
        spans=traced.spans,
    )


@asynccontextmanager
async def _surfaces(world: InProcessWorld, capture: _Capture) -> AsyncIterator[_Surfaces]:
    """Serve ``world`` over HTTP and MCP, with a key check that reports to ``capture``.

    The key check reads the world's permission store on the world's cache clock, so a
    test that breaks the store or advances the clock reaches it too.

    Args:
        world: The in-process canary world.
        capture: Where both transports and the key check write their telemetry.

    Yields:
        _Surfaces: The HTTP client and the MCP app, both started.
    """
    guard = AccessService(
        world.reader,
        AccessServiceOptions(environment=KEY_ENVIRONMENT),
        monotonic=world.clock.monotonic,
        telemetry=capture.access,
    )
    served = _Guarded(world.world, guard)
    mcp_app, registry = served_world(
        served,
        owner_token=OWNER_TOKEN,
        access_telemetry=capture.access,
        telemetry=capture.mcp,
    )
    async with canary_client(served, admin=world.admin, telemetry=capture.access) as http:
        async with mcp_app.router.lifespan_context(mcp_app):
            yield _Surfaces(world.keys, http, mcp_app, registry, capture)


@contextmanager
def _store_down(reader: PermissionReader) -> Iterator[None]:
    """Make every read of the permission store fail as an outage, with text of its own."""

    async def unavailable(*_: object, **__: object) -> NoReturn:
        raise HarborAuthorizationUnavailableError(f"permission store down at {OUTAGE_DETAIL}")

    with pytest.MonkeyPatch.context() as patch:
        for name in STORE_READS:
            patch.setattr(reader, name, unavailable)
        yield


async def _decisions_with_the_store_up(
    surfaces: _Surfaces,
) -> dict[tuple[Transport, AccessDecision], list[DecisionRecord]]:
    """Make the HTTP and MCP calls that end allowed, not found and forbidden."""
    employees = [str(canary_source_id("employees"))]
    return {
        (Transport.HTTP, AccessDecision.ALLOWED): await surfaces.decided(
            surfaces.search("hr.user", {"query": "CANARY-EMPLOYEES"})
        ),
        (Transport.HTTP, AccessDecision.NOT_FOUND): await surfaces.decided(
            surfaces.search("eng.user", {"query": "CANARY-EMPLOYEES", "source_ids": employees})
        ),
        (Transport.HTTP, AccessDecision.FORBIDDEN): await surfaces.decided(
            surfaces.search("hr.user", {"query": "CANARY-RECRUITING", "filters": HTTP_FACET_FILTER})
        ),
        (Transport.MCP, AccessDecision.ALLOWED): await surfaces.decided(
            surfaces.tool("hr.user", SEARCH_TOOL, {"query": "CANARY-EMPLOYEES"})
        ),
        (Transport.MCP, AccessDecision.NOT_FOUND): await surfaces.decided(
            surfaces.tool(
                "hr.user", SEARCH_TOOL, {"query": "CANARY-EMPLOYEES", "tenant_id": TENANT_B}
            )
        ),
        (Transport.MCP, AccessDecision.FORBIDDEN): await surfaces.decided(
            surfaces.tool(
                "hr.user", SEARCH_TOOL, {"query": "CANARY-RECRUITING", "filters": MCP_FACET_FILTER}
            )
        ),
    }


async def _every_key_searches_every_canary(surfaces: _Surfaces) -> None:
    """Have every corpus key search every canary token on both surfaces and ask who it is."""
    for key_name in KEY_NAMES:
        raw_key = surfaces.keys[key_name]
        for token in CANARY_TOKENS:
            await surfaces.search(key_name, {"query": token})
        await surfaces.http.get(ME_PATH, headers=bearer(raw_key))
        async with mcp_client(surfaces.mcp_app, f"Bearer {raw_key}") as session:
            for token in CANARY_TOKENS:
                await session.call_tool(SEARCH_TOOL, {"query": token}, raise_on_error=False)
            await session.call_tool(WHOAMI_TOOL, {}, raise_on_error=False)


async def _decisions_with_the_store_down(
    surfaces: _Surfaces, reader: PermissionReader, clock: ManualClock
) -> dict[tuple[Transport, AccessDecision], list[DecisionRecord]]:
    """Make the calls a permission outage refuses, the MCP one while its caller is resolved.

    hr.user's key is still cached for the HTTP search. The cache then expires, so the MCP
    call and the playground call refuse a key whose caller cannot be resolved.
    """
    with _store_down(reader):
        http = await surfaces.decided(surfaces.search("hr.user", {"query": "CANARY-RECRUITING"}))
        clock.advance(MAX_CACHE_TTL.total_seconds() + 1)
        mcp = await surfaces.decided(
            surfaces.tool("hr.user", SEARCH_TOOL, {"query": "CANARY-RECRUITING"})
        )
        await surfaces.playground(
            surfaces.keys["hr.user"], SEARCH_TOOL, {"query": "CANARY-RECRUITING"}
        )
    return {
        (Transport.HTTP, AccessDecision.UNAVAILABLE): http,
        (Transport.MCP, AccessDecision.UNAVAILABLE): mcp,
    }


def _needles(keys: Mapping[str, str]) -> dict[str, str]:
    """Return every value telemetry must never hold, by a label that is safe to print."""
    needles = {
        f"canary {token}": token
        for token in (*CANARY_TOKENS, STALE_EMPLOYEES_TOKEN, TYPED_TOOL, OUTAGE_DETAIL)
    }
    for name, raw_key in keys.items():
        needles[f"raw key of {name}"] = raw_key
        needles[f"secret of {name}'s key"] = raw_key.rpartition(".")[2]
    needles["owner token"] = OWNER_TOKEN
    needles.update({f"e-mail of {key.name}": key.email for key in CANARY_CORPUS.keys if key.email})
    return needles


def _log_texts(records: Sequence[logging.LogRecord]) -> list[str]:
    """Return each ``harborrag`` record's message, attributes and formatted exception."""
    formatter = logging.Formatter()
    return [
        " ".join(
            (
                record.getMessage(),
                repr(vars(record)),
                formatter.formatException(record.exc_info) if record.exc_info else "",
            )
        )
        for record in records
        if record.name == ROOT_LOGGER or record.name.startswith(f"{ROOT_LOGGER}.")
    ]


def _metric_texts(reader: InMemoryMetricReader) -> list[str]:
    """Return each metric point's instrument name and attributes."""
    data = reader.get_metrics_data()
    return [
        repr((metric.name, dict(point.attributes or {})))
        for resource in (data.resource_metrics if data is not None else ())
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.data.data_points
    ]


def _leaked(needles: Mapping[str, str], texts: Sequence[str]) -> list[str]:
    """Return the label of every needle some text holds."""
    return sorted(label for label, needle in needles.items() if any(needle in t for t in texts))


async def test_no_canary_key_or_email_in_logs_spans_or_metrics(
    world: InProcessWorld,
    harborrag_logs: list[logging.LogRecord],
    traced: _Tracing,
) -> None:
    """No log record, span or metric point holds a canary token, a key or an e-mail.

    The four HTTP and four MCP decision calls each leave one record with their decision,
    and hr.user's search for the superseded EMPLOYEES text keeps its one drop on both surfaces.
    The logs are checked to hold a decision record, the spans to hold a search of each
    surface and the metrics to be non-empty first, so a capture that misses what it is there
    for cannot pass.

    Kills: a log line or span attribute that carries the query, a refusal's own text or
    a raw key; the log exporter keeping tracebacks, which carry exception messages; a
    tool name a caller typed put into a label or span name, FastMCP's own included; a
    refusal's own error left as the cause of the text a client gets, whose message FastMCP
    writes to its span; a decision record that loses its drop counts; the HTTP spans or
    the MCP spans no longer reaching the capture, which the other surface's spans would
    hide. Its ``traced`` fixture kills the HTTP span patch outliving the test, either never
    undone or made on the global tracer lookup, which leaves the shared MCP telemetry
    sending every later tool span to this test's spans.
    """
    capture = _capture(traced)

    async with _surfaces(world, capture) as surfaces:
        decided = await _decisions_with_the_store_up(surfaces)
        await _every_key_searches_every_canary(surfaces)
        stale = await surfaces.decided(surfaces.search("hr.user", {"query": STALE_EMPLOYEES_TOKEN}))
        stale += await surfaces.decided(
            surfaces.tool("hr.user", SEARCH_TOOL, {"query": STALE_EMPLOYEES_TOKEN})
        )
        await surfaces.playground(OWNER_TOKEN, TYPED_TOOL, {"query": "CANARY-EMPLOYEES"})
        await surfaces.tool("hr.user", TYPED_TOOL, {"query": "CANARY-EMPLOYEES"})
        decided |= await _decisions_with_the_store_down(surfaces, world.reader, world.clock)

    logs = _log_texts(harborrag_logs)
    finished = capture.spans.get_finished_spans()
    spans = span_texts(finished)
    points = _metric_texts(capture.metrics)
    assert points
    assert SEARCH_SPANS - {span.name for span in finished} == set()
    assert any(DECISION_EVENT in text for text in logs)
    assert {
        name: [(r.transport, r.decision) for r in records] for name, records in decided.items()
    } == {name: [name] for name in decided}
    assert [record.dropped for record in stale] == [{DropReason.NOT_ACTIVE: 1}] * 2
    assert surfaces.statuses == [403, 503]
    needles = _needles(world.keys)
    assert {
        "logs": _leaked(needles, logs),
        "spans": _leaked(needles, spans),
        "metrics": _leaked(needles, points),
    } == {"logs": [], "spans": [], "metrics": []}


async def test_no_canary_key_or_email_in_the_explorers_and_catalogs_telemetry(
    world: InProcessWorld,
    harborrag_logs: list[logging.LogRecord],
    traced: _Tracing,
) -> None:
    """The Explorer's searches and refusals, and a refused catalog, leak nothing either.

    hr.user searches through the Explorer, sends it a mistyped, an extra and a blank
    argument, and names another tenant there and to the tool catalog. The Explorer then
    refuses hr.user during a permission outage.

    Kills: an argument FastMCP refuses before the tool runs, whose value it writes to its
    span; an Explorer refusal or a catalog refusal recorded with the error's own text.
    """
    pytest.importorskip("prefab_ui")
    capture = _capture(traced)

    async with _surfaces(world, capture) as surfaces:
        explorer = explorer_app(surfaces.registry, owner_token=OWNER_TOKEN)
        authorization = f"Bearer {surfaces.keys['hr.user']}"
        async with explorer.router.lifespan_context(explorer):
            async with mcp_client(explorer, authorization) as session:
                for arguments in (
                    {"query": "CANARY-EMPLOYEES"},
                    {"query": ["CANARY-EMPLOYEES"]},
                    {"query": "CANARY-EMPLOYEES", "CANARY-RECRUITING": 1},
                    {"query": " "},
                    {"query": "CANARY-EMPLOYEES", "tenant_id": TENANT_B},
                ):
                    await session.call_tool(EXPLORER_SEARCH, arguments, raise_on_error=False)
                refused_catalog = await surfaces.catalog("hr.user", TENANT_B)
                with _store_down(world.reader):
                    world.clock.advance(MAX_CACHE_TTL.total_seconds() + 1)
                    await session.call_tool(
                        EXPLORER_SEARCH, {"query": "CANARY-EMPLOYEES"}, raise_on_error=False
                    )

    assert refused_catalog == 404
    assert [(record.operation, record.decision) for record in capture.access.records] == [
        (SEARCH_TOOL, AccessDecision.ALLOWED),
        (EXPLORER_SEARCH, AccessDecision.INVALID_REQUEST),
        (EXPLORER_SEARCH, AccessDecision.INVALID_REQUEST),
        (EXPLORER_SEARCH, AccessDecision.INVALID_REQUEST),
        (SEARCH_TOOL, AccessDecision.NOT_FOUND),
        ("list_tools", AccessDecision.NOT_FOUND),
        (EXPLORER_SEARCH, AccessDecision.UNAVAILABLE),
    ]
    needles = _needles(world.keys)
    assert {
        "logs": _leaked(needles, _log_texts(harborrag_logs)),
        "spans": _leaked(needles, span_texts(capture.spans.get_finished_spans())),
        "metrics": _leaked(needles, _metric_texts(capture.metrics)),
    } == {"logs": [], "spans": [], "metrics": []}
