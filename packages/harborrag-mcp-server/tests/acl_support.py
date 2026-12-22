"""Shared harness for the MCP access-control tests: canary permissions, worlds and served apps.

Helpers only, no tests. Every key is synthetic and lives in memory; never print one.
"""

from __future__ import annotations

import secrets
import tempfile
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol, TypedDict, Unpack

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server import telemetry as fastmcp_telemetry
from pydantic import SecretStr
from starlette.middleware import Middleware

from harborrag_core.base import utc_now
from harborrag_core.contracts.reader import (
    EntityFindRequest,
    EntityFindResponse,
    RetrievalRequest,
    RetrievalResponse,
)
from harborrag_core.contracts.tools import BaseTool, ToolInvocationContext, ToolSpec
from harborrag_core.schemas.ids import ApiKeyId, TenantId, new_grant_id
from harborrag_core.security import AccessContext
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryCorpus,
    CanaryGrant,
    CanaryGroup,
    CanaryKey,
    CanaryTenant,
)
from harborrag_core.security.grants import CallerKind, Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import (
    AccessService,
    AccessServiceOptions,
    AccessTelemetry,
    ContextCache,
    DecisionRecord,
)
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_engine.tools.retrieval_inputs import TENANT_PROPERTY
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfiguration, McpConfigurationStore
from harborrag_mcp_server.server import McpServer, create_explorer_server, create_mcp_server
from harborrag_mcp_server.server.api_keys import (
    create_access_key_verifier,
    create_composite_verifier,
    create_counting_verifier,
)
from harborrag_mcp_server.server.callers import CallerSource, key_caller
from harborrag_mcp_server.server.http import (
    RouteAccess,
    create_local_token_verifier,
    register_http_routes,
)
from harborrag_mcp_server.server.http_auth import McpAuthRefusalCounter
from harborrag_mcp_server.server.request_limits import CredentialLimiter, RequestLimits
from harborrag_runtime.observability.access_telemetry import shared_access_telemetry
from harborrag_runtime.observability.mcp_telemetry import McpTelemetry, shared_mcp_telemetry
from harborrag_runtime.testing.chat_fakes import FakeChatFacade

if TYPE_CHECKING:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import ReadableSpan
    from starlette.applications import Starlette

    from harborrag_core.ports.reader import ReaderServices
    from harborrag_runtime.retrieval.facades import KnowledgeFacade
    from harborrag_runtime.testing.chat_fakes import FakeRuntime

MCP_PATH = "/mcp"
BASE_URL = "http://testserver"
KEY_ENVIRONMENT = "dev"
RECORDING_PROBE = "recording_probe"
READER_KEY = "reader"
"""The one key of a ``tenant_reader`` store."""
_READERS = "Readers"
_NO_LIMITS = RequestLimits(requests_per_second=0, max_in_flight=0)
_EMPTY_DIAGNOSTICS: Mapping[str, object] = {
    "candidate_hits": 0,
    "stale_candidates": 0,
    "unpublished_candidates": 0,
    "malformed_candidates": 0,
    "search_window": 0,
    "graph_nodes": 0,
    "graph_relations": 0,
    "graph_truncated": False,
    "duration_ms": 0.0,
    "graph_documents": [],
}
"""The diagnostics of a search that found nothing, as the vector search output requires."""
_READER_EMAIL = "reader@example.com"
UNUSED_CONFIGURATION_PATH = Path(tempfile.gettempdir()) / "harborrag-acl-mcp-unused.yaml"
"""Where the served apps keep their configuration; never written, keys cannot change it."""

INITIALIZE_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "harborrag-acl-test", "version": "1"},
    },
}
"""The JSON-RPC request an MCP client opens a session with."""
MCP_REQUEST_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
"""The headers every streamable-HTTP MCP request carries."""
CANONICAL_CHALLENGE = 'Bearer error="invalid_token", scope="mcp:read"'
"""The ``WWW-Authenticate`` header of every 401 on the MCP endpoint."""
CANONICAL_BODY = {"error": "invalid_token", "error_description": "invalid API key"}
"""The body of every 401 on the MCP endpoint."""


@dataclass
class ManualClock:
    """Wall and monotonic time that move together, and only when a test advances them.

    Attributes:
        start: Wall time when the clock was made. It is the real time, because
            FastMCP compares a token's expiry with the real clock.
        elapsed: Seconds advanced since ``start``.
    """

    start: datetime = field(default_factory=utc_now)
    elapsed: float = 0.0

    def wall(self) -> datetime:
        """Return the current wall time."""
        return self.start + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        """Return the seconds advanced so far, as a monotonic reading."""
        return self.elapsed

    def advance(self, seconds: float) -> None:
        """Move both clocks forward by ``seconds``."""
        self.elapsed += seconds


@dataclass(frozen=True)
class CanaryAccess:
    """The canary permission store, its raw keys and the access service over them.

    Attributes:
        store: The in-memory permission store, with controls for revocation and outages.
        keys: The raw key of each canary key name.
        clock: The clock the keys were issued at and the service reads.
        service: Resolves keys against ``store``, with its 60 second cache on ``clock``.
    """

    store: InMemoryAccessStore
    keys: Mapping[str, str]
    clock: ManualClock
    service: AccessService


def canary_access(corpus: CanaryCorpus = CANARY_CORPUS) -> CanaryAccess:
    """Build the canary store, its keys and an access service, all on one manual clock.

    Args:
        corpus: Tenants, groups, grants and keys to load.

    Returns:
        The store, the raw keys, the clock and the service.
    """
    clock = ManualClock()
    store, keys = InMemoryAccessStore.from_corpus(
        corpus, environment=KEY_ENVIRONMENT, issued_at=clock.wall()
    )
    service = AccessService(
        store,
        AccessServiceOptions(environment=KEY_ENVIRONMENT),
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    return CanaryAccess(store=store, keys=keys, clock=clock, service=service)


def verified_app(access: CanaryAccess) -> Starlette:
    """Serve the reader MCP server over HTTP, verifying every bearer as a HarborRAG key.

    The app has the counted key verifier, the side routes and the refusal counter, as
    the launched server has them.

    Args:
        access: The permission store and access service the verifier reads.

    Returns:
        The ASGI app. Enter its lifespan once per test, around every request.
    """
    app, _ = served_app(access)
    return app


class ServedParts(TypedDict, total=False):
    """The parts of a served registry a test may replace; each one omitted keeps its default.

    Attributes:
        tools: The catalog to serve; the reader catalog over no runtime when omitted.
        owner_token: A static owner token accepted beside the keys; keys only when omitted.
        configuration: The tool configuration in force when the tools are registered; the
            empty one when omitted.
        access_telemetry: Takes the registry's access decision records; the process's
            shared access telemetry when omitted.
        telemetry: Traces and counts the registry's tool calls; the process's shared MCP
            telemetry when omitted. The key verifier always counts into the shared one.
    """

    tools: list[BaseTool]
    owner_token: str
    configuration: McpConfiguration
    access_telemetry: AccessTelemetry
    telemetry: McpTelemetry


def served_app(
    access: CanaryAccess | AccessService, **parts: Unpack[ServedParts]
) -> tuple[Starlette, McpServer]:
    """Serve a registry that opens every call through ``access``, as ``verified_app`` serves it.

    The per-credential request limits are off, so a test may make many calls with one key
    in a second; ``test_request_limits.py`` covers the limits.

    Args:
        access: The access service the verifier and the registry read, or the canary access
            that holds it.
        **parts: The parts of the registry to replace, as ``ServedParts`` names them.

    Returns:
        The ASGI app, and the registry it serves. Enter the app's lifespan once per test.
    """
    owner_token = parts.get("owner_token")
    telemetry = parts.get("telemetry")
    access_telemetry = parts.get("access_telemetry")
    service = access if isinstance(access, AccessService) else access.service
    audit = McpAuditLog()
    registry = McpServer(
        tools=parts.get("tools"),
        audit=audit,
        access=service,
        telemetry=telemetry or shared_mcp_telemetry(),
        access_telemetry=access_telemetry or shared_access_telemetry(),
    )
    store = McpConfigurationStore(
        path=UNUSED_CONFIGURATION_PATH,
        configuration=parts.get("configuration") or McpConfiguration(),
        specs=registry.catalog_specs(),
        audit=audit,
        environment={},
    )
    registry.configuration = store
    keys = create_access_key_verifier(service)
    accepted = (
        keys
        if owner_token is None
        else create_composite_verifier([create_local_token_verifier(owner_token), keys])
    )
    verifier = create_counting_verifier(accepted, shared_mcp_telemetry())
    server = create_mcp_server(registry=registry, auth=verifier)
    if not isinstance(server, FastMCP):
        raise TypeError("create_mcp_server must return a FastMCP server")
    register_http_routes(
        server,
        mcp_path=MCP_PATH,
        registry=registry,
        configuration=store,
        access=RouteAccess(verifier, limiter=CredentialLimiter(_NO_LIMITS)),
    )
    app = server.http_app(
        path=MCP_PATH, middleware=[Middleware(McpAuthRefusalCounter, path=MCP_PATH)]
    )
    return app, registry


def explorer_app(registry: McpServer, *, owner_token: str | None = None) -> Starlette:
    """Serve the Explorer over ``registry``, verifying every bearer as a HarborRAG key.

    Args:
        registry: The registry to serve, with its access service.
        owner_token: The static owner token to accept beside the keys, as the launched
            server accepts it.

    Returns:
        The ASGI app. Enter its lifespan once per test.
    """
    if registry.access is None:
        raise AssertionError("the Explorer needs a registry with an access service")
    keys = create_access_key_verifier(registry.access)
    accepted = (
        keys
        if owner_token is None
        else create_composite_verifier([create_local_token_verifier(owner_token), keys])
    )
    verifier = create_counting_verifier(accepted, shared_mcp_telemetry())
    server = create_explorer_server(registry=registry, auth=verifier)
    if not isinstance(server, FastMCP):
        raise TypeError("create_explorer_server must return a FastMCP server")
    return server.http_app(
        path=MCP_PATH, middleware=[Middleware(McpAuthRefusalCounter, path=MCP_PATH)]
    )


@contextmanager
def fastmcp_spans_on(tracer: trace.Tracer) -> Iterator[None]:
    """Send the server spans FastMCP itself opens to ``tracer`` while the block runs."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fastmcp_telemetry, "get_tracer", lambda version=None: tracer)
        yield


def span_texts(spans: Sequence[ReadableSpan]) -> list[str]:
    """Return each finished span's name, attributes, events and status description."""
    return [
        repr(
            (
                span.name,
                dict(span.attributes or {}),
                [(event.name, dict(event.attributes or {})) for event in span.events],
                span.status.description,
            )
        )
        for span in spans
    ]


class CanaryWorld(Protocol):
    """A canary world MCP serves: the embedded search world or the live one."""

    @property
    def access(self) -> AccessService:
        """The access service the world's key check, access check and final check use."""
        ...

    @property
    def knowledge(self) -> KnowledgeFacade:
        """The world's knowledge facade, for reads by ID."""
        ...

    def runtime(self, chat: FakeChatFacade) -> FakeRuntime:
        """Return a runtime handle whose retrieval and knowledge facades read the world."""
        ...


def world_reader_services(world: CanaryWorld) -> ReaderServices:
    """Return the canary world's real retrieval and knowledge facades as reader services.

    ``graph`` is ``None``: every graph tool is closed under ACL, so no served tool reads it.

    Args:
        world: The canary world, embedded or live.

    Returns:
        The reader services a tool catalog is built over.
    """
    runtime = world.runtime(FakeChatFacade())
    return SimpleNamespace(retrieval=runtime.retrieval, knowledge=world.knowledge, graph=None)


def served_world(world: CanaryWorld, **parts: Unpack[ServedParts]) -> tuple[Starlette, McpServer]:
    """Serve the reader catalog over a canary world, as ``served_app`` serves a catalog.

    Every served tool reads the world's real readers, and the key check, the access check
    and the final check all use the world's access service. A world opened over a manual
    monotonic clock expires its key cache only when that clock is advanced.

    Args:
        world: The canary world, embedded or live.
        **parts: Further parts of the registry to replace, such as ``configuration``.

    Returns:
        The ASGI app, and the registry it serves. Enter the app's lifespan once per test.
    """
    return served_app(
        world.access,
        tools=build_reader_tool_catalog(world_reader_services(world), KnowledgeReferenceStore()),
        **parts,
    )


@asynccontextmanager
async def mcp_client(
    app: Starlette, authorization: str | None, *, headers: Mapping[str, str] | None = None
) -> AsyncIterator[Client[StreamableHttpTransport]]:
    """Open an MCP client session on ``app`` over the real streamable-HTTP transport.

    Args:
        app: The served app, with its lifespan already entered.
        authorization: The whole ``Authorization`` header, or ``None`` to send none.
        headers: Further headers sent with every request.

    Yields:
        Client[StreamableHttpTransport]: The connected client.
    """

    def asgi_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **_: object,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    sent = dict(headers or {})
    if authorization is not None:
        sent["Authorization"] = authorization
    transport = StreamableHttpTransport(
        f"{BASE_URL}{MCP_PATH}", headers=sent, httpx_client_factory=asgi_client
    )
    async with Client(transport) as client:
        yield client


class RecordingTool(BaseTool):
    """The ``recording_probe`` tool: records the context and arguments of every call it runs.

    Its schema takes the reader tools' ``tenant_id`` and a ``query``, and nothing else.

    Attributes:
        spec: The probe's name and schemas.
    """

    spec = ToolSpec(
        RECORDING_PROBE,
        "Record the invocation context of each call in a test.",
        {
            "type": "object",
            "properties": {"tenant_id": TENANT_PROPERTY, "query": {"type": "string"}},
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"const": True}},
            "additionalProperties": False,
        },
    )

    def __init__(self) -> None:
        self.contexts: list[ToolInvocationContext] = []
        self.arguments: list[dict[str, object]] = []

    async def call(
        self,
        arguments: dict[str, object],
        *,
        principal_id: str,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Record the call and answer ``{"ok": True}``."""
        del principal_id
        if context is None:
            raise AssertionError("the registry ran the probe without an invocation context")
        self.contexts.append(context)
        self.arguments.append(dict(arguments))
        return {"ok": True}


class RecordingRetrieval:
    """A retrieval reader that finds nothing and keeps each request in ``requests``, in order.

    A test sets ``failure`` to have every later search raise it, after recording the request.
    """

    def __init__(self) -> None:
        self.requests: list[RetrievalRequest | EntityFindRequest] = []
        self.failure: Exception | None = None

    async def search(self, request: RetrievalRequest) -> RetrievalResponse:
        """Record ``request`` and answer with no passages, or raise ``failure`` when set."""
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        return RetrievalResponse("search-1", request.lane, (), dict(_EMPTY_DIAGNOSTICS))

    async def find_entities(self, request: EntityFindRequest) -> EntityFindResponse:
        """Record ``request`` and answer with no entities."""
        self.requests.append(request)
        return EntityFindResponse("entities-1", ())


@dataclass
class RecordingAccessTelemetry:
    """Access telemetry that keeps every decision record and identified key, in order.

    Attributes:
        records: Decision records, in the order the calls ended.
        key_ids: Keys reported as identified, in order.
    """

    records: list[DecisionRecord] = field(default_factory=list)
    key_ids: list[ApiKeyId] = field(default_factory=list)

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Keep the key ID."""
        self.key_ids.append(key_id)

    def record_decision(self, record: DecisionRecord) -> None:
        """Keep the record."""
        self.records.append(record)

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Ignore the lookup; the access service's own tests time it."""
        del cache, seconds


class CountingTenantDirectory:
    """A tenant directory that lists fixed tenants, or fails, and counts its lookups.

    Args:
        tenants: The tenants every lookup returns.
        failure: The error every lookup raises instead, if any.
    """

    def __init__(self, tenants: list[str], failure: Exception | None = None) -> None:
        self.tenants = tenants
        self.failure = failure
        self.lookups = 0

    async def tenant_ids(self) -> list[TenantId]:
        """Count the lookup, then fail or return the fixed tenants."""
        self.lookups += 1
        if self.failure is not None:
            raise self.failure
        return [TenantId(tenant) for tenant in self.tenants]


def tenant_reader(tenant_id: str, *other_tenant_ids: str) -> CanaryAccess:
    """Build a store whose one key, ``READER_KEY``, reads ``tenant_id`` whole.

    For tests that call tools with the tenant IDs they used before keys had grants. With
    other tenants, the key reaches every tenant, so each call must name one.

    Args:
        tenant_id: The key's own tenant.
        *other_tenant_ids: Further tenants the store holds.

    Returns:
        The store, the key and the access service.
    """
    corpus = CanaryCorpus(
        tenants=tuple(CanaryTenant(tenant) for tenant in (tenant_id, *other_tenant_ids)),
        projects=(),
        sources=(),
        groups=(CanaryGroup(_READERS, tenant_id),),
        grants=(CanaryGrant(_READERS, GrantRole.READER, tenant_id),),
        keys=(CanaryKey(READER_KEY, CallerKind.USER, tenant_id, (_READERS,), _READER_EMAIL),),
        documents=(),
        expected=(),
    )
    access = canary_access(corpus)
    if other_tenant_ids:
        access.store.seed_grant(
            Grant(
                new_grant_id(),
                access.store.group_id(_READERS),
                ResourceRef(TenantId(tenant_id), all_tenants=True),
                GrantRole.READER,
            )
        )
    return access


def reader_callers(access: CanaryAccess) -> CallerSource:
    """Return the caller source of ``READER_KEY``, as stdio resolves its configured key."""
    return key_caller(access.service, SecretStr(access.keys[READER_KEY]))


def reader_context(tenant_id: str, principal_id: str = "reader-1") -> ToolInvocationContext:
    """Return a trusted in-process context for ``tenant_id``, with no scope and no caller."""
    return ToolInvocationContext(
        access=AccessContext(principal_id=principal_id, tenant_id=TenantId(tenant_id))
    )


async def raw_initialize(app: Starlette, authorization: str | None) -> httpx.Response:
    """Send one MCP ``initialize`` request over HTTP, with no MCP client in the way.

    Args:
        app: The served app, with its lifespan already entered.
        authorization: The whole ``Authorization`` header, or ``None`` to send none.

    Returns:
        The raw HTTP response.
    """
    headers = dict(MCP_REQUEST_HEADERS)
    if authorization is not None:
        headers["Authorization"] = authorization
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        return await client.post(MCP_PATH, headers=headers, json=INITIALIZE_REQUEST)


def same_key_other_secret(key: str) -> str:
    """Return a well-formed key with ``key``'s ID and another random secret."""
    prefix, _, secret = key.partition(".")
    other = secrets.token_urlsafe(32)
    while other == secret:
        other = secrets.token_urlsafe(32)
    return f"{prefix}.{other}"
