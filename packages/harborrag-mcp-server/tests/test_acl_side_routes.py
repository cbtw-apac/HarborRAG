"""The side routes, the owner token and the Explorer use the caller of the presented key.

The static owner token administers this server's configuration and reads no data. The tool
catalog and the Explorer take a key caller's tenant from ``AccessService.check_request``,
never from token claims. Identity tests run over the real streamable-HTTP transport,
because the in-memory MCP client skips bearer authentication.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
import pytest
from acl_support import (
    BASE_URL,
    MCP_PATH,
    RECORDING_PROBE,
    UNUSED_CONFIGURATION_PATH,
    CanaryAccess,
    CountingTenantDirectory,
    RecordingAccessTelemetry,
    RecordingRetrieval,
    RecordingTool,
    canary_access,
    explorer_app,
    fastmcp_spans_on,
    mcp_client,
    served_app,
    span_texts,
)
from fastmcp import FastMCP
from fastmcp.client.client import CallToolResult
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from mcp.types import TextContent
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.applications import Starlette

from harborrag_core.contracts.access import AccessOutcome
from harborrag_core.contracts.errors import (
    HarborAuthorizationUnavailableError,
    TenantRequiredError,
)
from harborrag_core.contracts.tools import BaseTool
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.schemas.ids import TenantId, new_grant_id
from harborrag_core.security.canary_corpus import TENANT_A, TENANT_B
from harborrag_core.security.grants import CallerKind, Grant, GrantRole, ResourceRef
from harborrag_engine.security import AccessDecision, Transport
from harborrag_engine.security.access_admin_inputs import TENANT_ID_MESSAGE
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfiguration, McpConfigurationStore
from harborrag_mcp_server.server import McpServer, create_mcp_server
from harborrag_mcp_server.server.http import (
    RouteAccess,
    create_local_token_verifier,
    register_http_routes,
)
from harborrag_mcp_server.server.http_auth import READ_SCOPE
from harborrag_runtime.observability.mcp_telemetry import (
    UNKNOWN_TOOL,
    AuthFailureReason,
    McpTelemetry,
    ToolCallStatus,
    shared_mcp_telemetry,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

OWNER_TOKEN = "owner-token-for-tests-at-least-32-bytes-long"
CLAIMS_ONLY_TOKEN = "claims-only-reader-token-for-tests-at-least-32-bytes"
"""A reader token that names a tenant in its claims and carries no caller."""
UNAUTHENTICATED_TEXT = "unauthenticated: invalid API key"
NOT_FOUND_TEXT = "not_found: not found"
UNAVAILABLE_TEXT = "unavailable: permissions could not be read; retry later"
TENANT_REQUIRED_TEXT = "tenant_required: tenant_id is required"
UNKNOWN_TENANT = "CANARY-NOPE"
CATALOG_ROUTE = "/api/tools"
CALL_ROUTE = "/api/tools/call"
CANARY_QUERY = "CANARY-QUERY-7f3a"
"""A query no audit record may hold in clear."""
SEARCH_TOOL = "vector_search"
EXPLORER_SEARCH = "explorer_search"
EXPLORER_OPEN = "open_explorer"
TOOL_CALLS = "harborrag.mcp.tool.calls"
TENANT_PLACEHOLDER = "<tenant>"


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[AuthFailureReason]:
    """Collect every auth refusal the MCP telemetry counts during the test."""
    counted: list[AuthFailureReason] = []
    monkeypatch.setattr(shared_mcp_telemetry(), "record_auth_failure", counted.append)
    return counted


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@asynccontextmanager
async def _http(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    """Open a plain HTTP client on ``app``, whose lifespan the test has entered."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        yield client


async def _playground(
    app: Starlette, key: str, name: str, arguments: Mapping[str, object]
) -> httpx.Response:
    """Call one tool through the Tool Playground route."""
    async with _http(app) as http:
        return await http.post(
            CALL_ROUTE, headers=_bearer(key), json={"name": name, "arguments": dict(arguments)}
        )


def _seed_all_tenants_grant(access: CanaryAccess, group_name: str) -> None:
    """Give ``group_name`` a reader grant over every tenant, in the store."""
    access.store.seed_grant(
        Grant(
            new_grant_id(),
            access.store.group_id(group_name),
            ResourceRef(TenantId(TENANT_A), all_tenants=True),
            GrantRole.READER,
        )
    )


def _explorer_app(
    access: CanaryAccess, tool: BaseTool, *, owner_token: str | None = None
) -> tuple[Starlette, McpServer]:
    """Serve the Explorer over ``tool``, verifying every bearer as a HarborRAG key.

    With ``owner_token``, the static owner token is accepted beside the keys, as the
    launched server accepts it.
    """
    registry = McpServer(tools=[tool], audit=McpAuditLog(), access=access.service)
    return explorer_app(registry, owner_token=owner_token), registry


@dataclass(frozen=True)
class _Watched:
    """The access decision records and the tool-call counts of one registry.

    Attributes:
        decisions: Every decision record the registry and its transports left, in order.
        metrics: The reader of the registry's tool-call counts.
    """

    decisions: RecordingAccessTelemetry
    metrics: InMemoryMetricReader

    def decided(self) -> list[tuple[str, AccessOutcome]]:
        """Return the operation and the decision of each record, in order, all made over MCP."""
        assert {record.transport for record in self.decisions.records} <= {Transport.MCP}
        return [(record.operation, record.decision) for record in self.decisions.records]

    def counted(self) -> dict[tuple[str, str], int]:
        """Return the tool-call counts by tool label and status."""
        data = self.metrics.get_metrics_data()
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


def _text(result: CallToolResult) -> str:
    """Return the text of a tool call's one content block."""
    (block,) = result.content
    assert isinstance(block, TextContent)
    return block.text


def _whole(result: CallToolResult) -> str:
    """Return everything a client received from a tool call as JSON: texts, flag and result."""
    texts = [block.text for block in result.content if isinstance(block, TextContent)]
    assert len(texts) == len(result.content)
    return json.dumps(
        {"texts": texts, "is_error": result.is_error, "structured": result.structured_content},
        sort_keys=True,
    )


def _watched(registry: McpServer) -> _Watched:
    """Point the registry's decision records and tool-call counts at fresh recorders."""
    decisions = RecordingAccessTelemetry()
    metrics = InMemoryMetricReader()
    registry.access_telemetry = decisions
    registry.telemetry = McpTelemetry(
        meter=MeterProvider(metric_readers=[metrics]).get_meter("test")
    )
    return _Watched(decisions, metrics)


async def test_owner_token_reads_no_data() -> None:
    """The owner token administers the server, and every tool call it makes is refused.

    Kills: the owner token falling back to a whole-tenant or every-tenant scope, as its old
    ``tenants: ["*"]`` claim gave it, and that claim minted again.
    """
    access = canary_access()
    recording = RecordingTool()
    app, _ = served_app(access, tools=[recording], owner_token=OWNER_TOKEN)
    owner = await create_local_token_verifier(OWNER_TOKEN).verify_token(OWNER_TOKEN)

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {OWNER_TOKEN}") as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(RECORDING_PROBE, {"tenant_id": TENANT_A})
        playground = await _playground(app, OWNER_TOKEN, RECORDING_PROBE, {"tenant_id": TENANT_A})
        async with _http(app) as http:
            configuration = await http.get("/api/config", headers=_bearer(OWNER_TOKEN))

    assert str(raised.value) == UNAUTHENTICATED_TEXT
    assert playground.status_code == 403
    assert recording.contexts == []
    assert configuration.status_code == 200
    assert owner is not None
    assert "tenants" not in owner.claims


async def test_tool_catalog_route_offers_a_key_caller_only_its_tenant(
    refusals: list[AuthFailureReason],
) -> None:
    """A key's catalog is its own tenant's, and another tenant answers as a missing one.

    Kills: the tenant directory crossing tenants for a key, the tenant query parameter
    trusted without the access check, the old 403 tenant refusal, and catalog refusals
    left uncounted.
    """
    access = canary_access()
    app, registry = served_app(access, tools=[RecordingTool()])
    directory = CountingTenantDirectory([TENANT_A, TENANT_B])
    registry.tenant_directory = directory
    key = access.keys["hr.user"]

    async with app.router.lifespan_context(app), _http(app) as http:
        own = await http.get(CATALOG_ROUTE, headers=_bearer(key))
        other = await http.get(CATALOG_ROUTE, params={"tenant_id": TENANT_B}, headers=_bearer(key))
        unknown = await http.get(
            CATALOG_ROUTE, params={"tenant_id": UNKNOWN_TENANT}, headers=_bearer(key)
        )

    catalog = own.json()
    assert own.status_code == 200
    assert catalog["tenant_id"] == TENANT_A
    assert catalog["tenants"] == [TENANT_A]
    assert catalog["any_tenant"] is False
    assert catalog["role"] == "reader"
    assert [tool["name"] for tool in catalog["tools"]] == [RECORDING_PROBE]
    assert directory.lookups == 0
    assert other.status_code == unknown.status_code == 404
    assert other.json() == unknown.json() == {"error": NOT_FOUND_TEXT}
    assert refusals == [AuthFailureReason.TENANT_DENIED, AuthFailureReason.TENANT_DENIED]


async def test_tool_catalog_offers_every_tenant_to_the_owner_and_an_all_tenants_key() -> None:
    """The owner and a key over every tenant choose among every tenant; a named one is theirs.

    Kills: a key over every tenant refused for naming none or bound to its own tenant,
    and the owner bound to one tenant.
    """
    access = canary_access()
    _seed_all_tenants_grant(access, "Engineering")
    app, registry = served_app(access, tools=[RecordingTool()], owner_token=OWNER_TOKEN)
    registry.tenant_directory = CountingTenantDirectory([TENANT_A, TENANT_B])
    key = access.keys["eng.user"]

    async with app.router.lifespan_context(app), _http(app) as http:
        owner = await http.get(CATALOG_ROUTE, headers=_bearer(OWNER_TOKEN))
        every = await http.get(CATALOG_ROUTE, headers=_bearer(key))
        named = await http.get(CATALOG_ROUTE, params={"tenant_id": TENANT_B}, headers=_bearer(key))

    expected = {"tenant_id": None, "any_tenant": True, "tenants": [TENANT_A, TENANT_B]}
    assert {name: owner.json()[name] for name in expected} == expected
    assert owner.json()["role"] == "owner"
    assert {name: every.json()[name] for name in expected} == expected
    assert every.json()["role"] == "reader"
    assert named.status_code == 200
    assert named.json()["tenant_id"] == TENANT_B
    assert "tenants" not in named.json()


async def test_tool_catalog_refuses_a_token_that_is_neither_a_key_nor_the_owner() -> None:
    """A reader token with no caller, such as a key file's, gets 403 whatever it claims.

    Kills: the catalog's owner path without the administration check, which would give
    such a token every tenant's catalog.
    """
    access = canary_access()
    registry = McpServer(tools=[RecordingTool()], audit=McpAuditLog(), access=access.service)
    configuration = McpConfigurationStore(
        path=UNUSED_CONFIGURATION_PATH,
        configuration=McpConfiguration(),
        specs=registry.list_tools(),
        audit=registry.audit,
        environment={},
    )
    claims_only = StaticTokenVerifier(
        tokens={
            CLAIMS_ONLY_TOKEN: {
                "client_id": "mcp-key:file",
                "sub": "user-file",
                "role": "reader",
                "tenants": [TENANT_A],
                "scopes": [READ_SCOPE],
            }
        },
        required_scopes=[READ_SCOPE],
    )
    server = create_mcp_server(registry=registry, auth=claims_only)
    if not isinstance(server, FastMCP):
        raise TypeError("create_mcp_server must return a FastMCP server")
    register_http_routes(
        server,
        mcp_path=MCP_PATH,
        registry=registry,
        configuration=configuration,
        access=RouteAccess(claims_only),
    )
    app = server.http_app(path=MCP_PATH)

    async with app.router.lifespan_context(app), _http(app) as http:
        response = await http.get(CATALOG_ROUTE, headers=_bearer(CLAIMS_ONLY_TOKEN))

    assert response.status_code == 403
    assert "administer" in response.json()["error"]


async def test_tool_catalog_answers_an_outage_as_unavailable() -> None:
    """A key whose permissions cannot be read gets 503, never a refusal or the owner's catalog.

    Kills: an outage on the catalog read as a token that is not a key (403), or as not found;
    and an outage there that leaves no record.
    """
    access = canary_access()
    access.store.fail = True
    app, registry = served_app(access, tools=[RecordingTool()])
    watched = _watched(registry)

    async with app.router.lifespan_context(app), _http(app) as http:
        response = await http.get(CATALOG_ROUTE, headers=_bearer(access.keys["eng.user"]))

    assert (response.status_code, response.json()) == (503, {"error": UNAVAILABLE_TEXT})
    assert watched.decided() == [("list_tools", AccessOutcome.UNAVAILABLE)]


async def test_each_keys_catalog_request_leaves_one_decision_record() -> None:
    """A key's own catalog, another tenant's and an all-tenants key's each leave one record.

    The owner token has no caller, so its request leaves none.

    Kills: a refused catalog request that is only counted; a key over every tenant that may
    choose one recorded as refused; and the owner's request recorded as an outage.
    """
    access = canary_access()
    _seed_all_tenants_grant(access, "Engineering")
    app, registry = served_app(access, tools=[RecordingTool()], owner_token=OWNER_TOKEN)
    watched = _watched(registry)

    async with app.router.lifespan_context(app), _http(app) as http:
        for bearer, parameters in (
            (access.keys["hr.user"], {}),
            (access.keys["hr.user"], {"tenant_id": TENANT_B}),
            (access.keys["eng.user"], {}),
            (OWNER_TOKEN, {}),
        ):
            await http.get(CATALOG_ROUTE, headers=_bearer(bearer), params=parameters)

    assert watched.decided() == [
        ("list_tools", AccessOutcome.ALLOWED),
        ("list_tools", AccessOutcome.NOT_FOUND),
        ("list_tools", AccessOutcome.ALLOWED),
    ]
    assert [record.tenant_id for record in watched.decisions.records] == [TENANT_A, None, None]


async def test_playground_refuses_a_tool_name_with_a_lone_surrogate() -> None:
    """A tool name JSON can carry and UTF-8 cannot is refused as invalid, not failed with 500.

    Kills: the name repeated in an answer that cannot be encoded.
    """
    access = canary_access()
    app, _ = served_app(access, tools=[RecordingTool()])

    async with app.router.lifespan_context(app), _http(app) as http:
        response = await http.post(
            CALL_ROUTE,
            headers={**_bearer(access.keys["hr.user"]), "Content-Type": "application/json"},
            content=b'{"name": "probe\\ud800", "arguments": {}}',
        )

    assert (response.status_code, response.json()) == (
        422,
        {"error": "name must hold no control or invisible characters"},
    )


@pytest.mark.parametrize(
    ("named", "message"),
    [
        pytest.param("*", "tenant_id must name one tenant, not *", id="wildcard"),
        pytest.param("t" * 129, "tenant_id must be at most 128 characters", id="too-long"),
        pytest.param(f"{TENANT_B}\x00", TENANT_ID_CHARACTER_MESSAGE, id="nul"),
        pytest.param(f"{TENANT_B}\x1f", TENANT_ID_CHARACTER_MESSAGE, id="trailing-unit-sep"),
        pytest.param(f"{TENANT_B}\u2028", TENANT_ID_CHARACTER_MESSAGE, id="line-separator"),
        pytest.param("CANARY TENANT-B", TENANT_ID_CHARACTER_MESSAGE, id="inner-space"),
        pytest.param(f" {TENANT_B} ", TENANT_ID_CHARACTER_MESSAGE, id="padded"),
    ],
)
async def test_tool_catalog_refuses_a_tenant_a_tool_call_would_refuse(
    named: str, message: str
) -> None:
    """The catalog's ``tenant_id`` gets the tool calls' validation, for a key and the owner.

    The key reaches every tenant, so a tenant that got through would be looked up.

    Kills: the catalog passing ``*``, an over-long tenant, or one holding whitespace or a
    control character, to the access check, which gave a key 404 and the owner a catalog
    labelled with it; a padded tenant stripped and listed.
    """
    access = canary_access()
    _seed_all_tenants_grant(access, "HR")
    app, _ = served_app(access, tools=[RecordingTool()], owner_token=OWNER_TOKEN)

    async with app.router.lifespan_context(app), _http(app) as http:
        responses = [
            await http.get(CATALOG_ROUTE, params={"tenant_id": named}, headers=_bearer(token))
            for token in (access.keys["hr.user"], OWNER_TOKEN)
        ]

    assert [(response.status_code, response.json()) for response in responses] == [
        (422, {"error": message})
    ] * 2
    assert access.store.calls["locate"] == 0


async def test_playground_refuses_a_lone_surrogate_tenant_as_invalid() -> None:
    """A tenant ending in a lone surrogate, valid JSON text, answers 422 before any lookup.

    The body is sent as ASCII JSON, so the surrogate arrives as a JSON escape, which
    ``json.loads`` keeps.

    Kills: surrogates left out of the tenant rule, so the scope model refuses the tenant
    with an unexpected error and the call answers 500.
    """
    access = canary_access()
    _seed_all_tenants_grant(access, "HR")
    app, _ = served_app(access, tools=[RecordingTool()])
    body = json.dumps(
        {"name": RECORDING_PROBE, "arguments": {"tenant_id": f"{TENANT_B}\ud800"}}
    ).encode("ascii")

    async with app.router.lifespan_context(app), _http(app) as http:
        response = await http.post(
            CALL_ROUTE,
            headers={**_bearer(access.keys["hr.user"]), "Content-Type": "application/json"},
            content=body,
        )

    assert (response.status_code, response.json()) == (
        422,
        {"error": TENANT_ID_CHARACTER_MESSAGE},
    )
    assert access.store.calls["locate"] == 0


async def test_playground_refusals_before_the_registry_are_audited() -> None:
    """A playground call by a token without a caller is audited as /mcp audits it.

    The owner token's 403 and an outage's 503 are both recorded under the unauthenticated
    principal, with the arguments kept only as a digest.

    Kills: a refusal raised before the registry left out of the audit trail, and the
    arguments recorded in clear.
    """
    access = canary_access()
    recording = RecordingTool()
    app, registry = served_app(access, tools=[recording], owner_token=OWNER_TOKEN)
    arguments = {"tenant_id": TENANT_A, "query": CANARY_QUERY}

    async with app.router.lifespan_context(app):
        owner = await _playground(app, OWNER_TOKEN, RECORDING_PROBE, arguments)
        access.store.fail = True
        outage = await _playground(app, access.keys["eng.user"], RECORDING_PROBE, arguments)

    assert (owner.status_code, outage.status_code) == (403, 503)
    finished = [entry for entry in registry.audit.entries if "outcome" in entry]
    assert [(entry["principal_id"], entry["error_type"]) for entry in finished] == [
        ("unauthenticated", "HarborAuthError"),
        ("unauthenticated", "HarborAuthorizationUnavailableError"),
    ]
    assert {entry["tool"] for entry in registry.audit.entries} == {RECORDING_PROBE}
    assert CANARY_QUERY not in json.dumps(registry.audit.entries)
    assert recording.contexts == []


async def test_explorer_binds_the_callers_tenant() -> None:
    """An Explorer search that names no tenant runs in the caller's own tenant.

    A typed tenant outside the grants answers as not found. Each search leaves exactly the
    one decision record its reader tool leaves, and finding the tenant leaves none.

    Kills: the Explorer reading the tenant from token claims; a typed tenant replaced by
    the caller's own; a decision scope around finding the tenant that also records a call
    that went on, which logs a false ``unavailable`` decision for every Explorer call.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = _explorer_app(access, VectorSearchTool(reader=retrieval))
    watched = _watched(registry)

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {access.keys['hr.user']}") as client:
            own = await client.call_tool(EXPLORER_SEARCH, {"query": "harbor"})
            named = await client.call_tool(
                EXPLORER_SEARCH, {"query": "harbor", "tenant_id": TENANT_A}
            )
            with pytest.raises(ToolError) as raised:
                await client.call_tool(EXPLORER_SEARCH, {"query": "harbor", "tenant_id": TENANT_B})

    assert own.structured_content is not None
    assert own.structured_content["tenant_id"] == TENANT_A
    assert named.structured_content == own.structured_content
    assert [request.access.tenant_id for request in retrieval.requests] == [TENANT_A, TENANT_A]
    assert str(raised.value) == NOT_FOUND_TEXT
    assert watched.decided() == [
        (SEARCH_TOOL, AccessOutcome.ALLOWED),
        (SEARCH_TOOL, AccessOutcome.ALLOWED),
        (SEARCH_TOOL, AccessOutcome.NOT_FOUND),
    ]


async def test_explorer_refuses_an_all_tenants_key_that_names_no_tenant() -> None:
    """A key over every tenant must name one on the Explorer, as it must on ``/mcp``.

    A search and an opening that name none answer ``tenant_required`` with the text
    ``/mcp`` gives and run no search. Each is counted, audited under the key's user and
    recorded with the key, as ``/mcp`` attributes the same refusal. A named tenant is
    searched.

    Kills: the Explorer filling in the caller's own tenant for a key over every tenant,
    which searches that tenant whole while ``/mcp`` refuses the same call; the refusal
    audited under the unauthenticated principal, or recorded without the verified key,
    as if no key stood behind it.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    _seed_all_tenants_grant(access, "Engineering")
    retrieval = RecordingRetrieval()
    app, registry = _explorer_app(access, VectorSearchTool(reader=retrieval))
    watched = _watched(registry)
    mcp_app, _ = served_app(access, tools=[VectorSearchTool(reader=RecordingRetrieval())])
    authorization = f"Bearer {access.keys['eng.user']}"

    async with app.router.lifespan_context(app), mcp_app.router.lifespan_context(mcp_app):
        async with mcp_client(mcp_app, authorization) as client:
            on_mcp = await client.call_tool(SEARCH_TOOL, {"query": "harbor"}, raise_on_error=False)
        async with mcp_client(app, authorization) as client:
            unnamed = [
                await client.call_tool(EXPLORER_SEARCH, {"query": "harbor"}, raise_on_error=False),
                await client.call_tool(EXPLORER_OPEN, {}, raise_on_error=False),
            ]
            await client.call_tool(EXPLORER_SEARCH, {"query": "harbor", "tenant_id": TENANT_B})

    assert [(answer.is_error, _text(answer)) for answer in unnamed] == [
        (True, TENANT_REQUIRED_TEXT)
    ] * 2
    assert (on_mcp.is_error, _text(on_mcp)) == (True, TENANT_REQUIRED_TEXT)
    assert [request.access.tenant_id for request in retrieval.requests] == [TENANT_B]
    assert watched.decided() == [
        (EXPLORER_SEARCH, AccessOutcome.TENANT_REQUIRED),
        (EXPLORER_OPEN, AccessOutcome.TENANT_REQUIRED),
        (SEARCH_TOOL, AccessOutcome.ALLOWED),
    ]
    assert watched.counted() == {
        (UNKNOWN_TOOL, ToolCallStatus.REFUSED.value): 2,
        (SEARCH_TOOL, ToolCallStatus.OK.value): 1,
    }
    user_id = access.store.user_id("eng.user")
    assert [
        (record.key_id, record.caller_kind, record.caller_id)
        for record in watched.decisions.records[:2]
    ] == [(access.store.key_id("eng.user"), CallerKind.USER, str(user_id))] * 2
    refusals = [
        (entry["tool"], entry["principal_id"])
        for entry in registry.audit.entries
        if entry.get("error_type") == TenantRequiredError.__name__
    ]
    assert refusals == [(EXPLORER_SEARCH, f"user:{user_id}"), (EXPLORER_OPEN, f"user:{user_id}")]


async def test_explorer_opened_on_a_typed_tenant_without_a_query_reads_nothing() -> None:
    """Opening the Explorer on a typed tenant, with no query, checks and reads nothing.

    Another tenant and a missing one open the same view, so the opening tells nothing
    about which tenants exist. No reader tool runs, nothing is audited, counted or
    recorded, and the store sees only the key check. The first search in that view is
    checked in full and answers as not found.

    Kills: an opening that runs a search or reads the permission store for a typed tenant,
    and an opening that answers an existing tenant unlike a missing one.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = _explorer_app(access, VectorSearchTool(reader=retrieval))
    watched = _watched(registry)
    opened: list[str] = []

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {access.keys['hr.user']}") as client:
            for tenant in (TENANT_B, UNKNOWN_TENANT):
                answer = await client.call_tool(EXPLORER_OPEN, {"tenant_id": tenant})
                opened.append(_whole(answer).replace(tenant, TENANT_PLACEHOLDER))
            store_reads = dict(access.store.calls)
            audited = len(registry.audit.entries)
            with pytest.raises(ToolError) as raised:
                await client.call_tool(EXPLORER_SEARCH, {"query": "harbor", "tenant_id": TENANT_B})

    assert opened[0] == opened[1]
    assert retrieval.requests == []
    assert audited == 0
    assert store_reads == {"load_key": 1}
    assert str(raised.value) == NOT_FOUND_TEXT
    assert watched.decided() == [(SEARCH_TOOL, AccessOutcome.NOT_FOUND)]


@pytest.mark.parametrize(
    ("tool", "tenant", "text"),
    [
        (EXPLORER_SEARCH, f"{TENANT_A}\n", TENANT_ID_CHARACTER_MESSAGE),
        (EXPLORER_SEARCH, f"\t{TENANT_A}", TENANT_ID_CHARACTER_MESSAGE),
        (EXPLORER_SEARCH, "\x1f", TENANT_ID_CHARACTER_MESSAGE),
        (EXPLORER_OPEN, f"{TENANT_A}\u2028", TENANT_ID_CHARACTER_MESSAGE),
        (EXPLORER_OPEN, f"{TENANT_A}\u200b", TENANT_ID_CHARACTER_MESSAGE),
        (EXPLORER_SEARCH, "*", "tenant_id must name one tenant, not *"),
        (EXPLORER_OPEN, "*", "tenant_id must name one tenant, not *"),
        (EXPLORER_SEARCH, "t" * 129, "tenant_id must be at most 128 characters"),
        (EXPLORER_SEARCH, "  ", TENANT_ID_CHARACTER_MESSAGE),
        (EXPLORER_SEARCH, f" {TENANT_A} ", TENANT_ID_CHARACTER_MESSAGE),
        (EXPLORER_OPEN, "__platform__", TENANT_ID_MESSAGE),
    ],
)
async def test_explorer_refuses_a_malformed_tenant_as_mcp_does(
    tool: str, tenant: str, text: str
) -> None:
    """A malformed tenant never becomes a valid search or an implicit home tenant.

    The refusal is audited under the caller, counted as refused and recorded as an invalid
    request, as ``/mcp`` treats it.

    Kills: a malformed tenant replaced by the caller's own, such as a padded one stripped
    or a whitespace-only one read as naming none, or sent on to the access check; and a
    refusal that leaves no count or no record.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = _explorer_app(access, VectorSearchTool(reader=retrieval))
    watched = _watched(registry)
    caller = await access.service.context_for_key(access.keys["hr.user"])
    arguments = {"tenant_id": tenant}
    if tool == EXPLORER_SEARCH:
        arguments["query"] = CANARY_QUERY

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {access.keys['hr.user']}") as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(tool, arguments)

    assert str(raised.value) == text
    assert retrieval.requests == []
    assert access.store.calls["locate"] == 0
    principal = caller.caller.principal_id
    assert _explorer_refusals(registry) == [
        (principal, None),
        (principal, "HarborValidationError"),
    ]
    assert watched.decided() == [(tool, AccessDecision.INVALID_REQUEST)]
    assert watched.counted() == {(UNKNOWN_TOOL, ToolCallStatus.REFUSED.value): 1}


@dataclass(frozen=True)
class _RefusedCall:
    """An Explorer call whose arguments are refused.

    Attributes:
        tool: The Explorer tool called.
        arguments: What it is called with.
        text: What a caller with a valid key reads.
    """

    tool: str
    arguments: Mapping[str, object]
    text: str


_OPEN_ARGUMENTS = 'arguments: allows only ["query","tenant_id","mode"]'


@pytest.mark.parametrize(
    "call",
    [
        _RefusedCall(EXPLORER_OPEN, {"q": CANARY_QUERY}, _OPEN_ARGUMENTS),
        _RefusedCall(EXPLORER_OPEN, {CANARY_QUERY: 1}, _OPEN_ARGUMENTS),
        _RefusedCall(EXPLORER_SEARCH, {}, "arguments.query: Missing required argument"),
        _RefusedCall(
            EXPLORER_SEARCH,
            {"query": [CANARY_QUERY]},
            "arguments.query: Input should be a valid string",
        ),
        _RefusedCall(
            EXPLORER_SEARCH,
            {"query": CANARY_QUERY, "tenant_id": None},
            "arguments.tenant_id: Input should be a valid string",
        ),
        _RefusedCall(
            EXPLORER_SEARCH,
            {"query": "harbor", "mode": CANARY_QUERY},
            "arguments.mode: Input should be 'evidence'",
        ),
        _RefusedCall(EXPLORER_SEARCH, {"query": "  "}, "Enter a question or keywords to search."),
    ],
    ids=["extra", "extra_name", "missing", "mistyped", "null_tenant", "mode", "blank_query"],
)
@pytest.mark.parametrize(
    ("token", "refusal"),
    [
        ("hr.user", None),
        ("owner", (UNAUTHENTICATED_TEXT, "HarborAuthError", AccessOutcome.UNAUTHENTICATED)),
        (
            "outage",
            (
                UNAVAILABLE_TEXT,
                "HarborAuthorizationUnavailableError",
                AccessOutcome.UNAVAILABLE,
            ),
        ),
    ],
    ids=["key", "owner", "outage"],
)
async def test_explorer_arguments_it_refuses_leave_a_trail_without_their_values(
    call: _RefusedCall,
    token: str,
    refusal: tuple[str, str, AccessOutcome] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Arguments the Explorer refuses are counted, audited and recorded, and never repeated.

    The client reads which argument to correct. A call whose caller cannot be resolved is
    refused for that instead, so its arguments tell it nothing.

    Kills: arguments FastMCP refuses before the Explorer runs, which leaves no trail and
    writes the caller's values to its span; a refused request recorded as allowed; an
    unresolved caller told about its arguments; and every refused call audited as if it had
    sent none, so the trail cannot tell two of them apart.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = _explorer_app(
        access, VectorSearchTool(reader=retrieval), owner_token=OWNER_TOKEN
    )
    watched = _watched(registry)
    caller = await access.service.context_for_key(access.keys["hr.user"])
    access.store.fail = token == "outage"
    bearer = {"owner": OWNER_TOKEN, "hr.user": access.keys["hr.user"]}.get(
        token, access.keys["eng.user"]
    )
    spans = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(spans))

    async with app.router.lifespan_context(app):
        with fastmcp_spans_on(tracing.get_tracer("test")):
            async with mcp_client(app, f"Bearer {bearer}") as client:
                with pytest.raises(ToolError) as raised:
                    await client.call_tool(call.tool, dict(call.arguments))

    expected_text, error_type, decision = refusal or (
        call.text,
        "HarborValidationError",
        AccessDecision.INVALID_REQUEST,
    )
    principal = caller.caller.principal_id if refusal is None else "unauthenticated"
    status = ToolCallStatus.ERROR if token == "outage" else ToolCallStatus.REFUSED
    assert str(raised.value) == expected_text
    assert _explorer_refusals(registry) == [(principal, None), (principal, error_type)]
    assert _audits_what_was_sent(registry, call.arguments)
    assert watched.decided() == [(call.tool, decision)]
    assert watched.counted() == {(UNKNOWN_TOOL, status.value): 1}
    assert retrieval.requests == []
    written = span_texts(spans.get_finished_spans())
    assert any(call.tool in span for span in written)
    assert CANARY_QUERY not in "".join((*written, caplog.text))


async def test_explorer_read_that_names_nothing_leaves_a_trail() -> None:
    """A read that names no evidence and no document is refused, counted, audited and recorded.

    Kills: the refusal raised as plain text, which leaves no trail of the call.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    registry = McpServer(audit=McpAuditLog(), access=access.service)
    app = explorer_app(registry)
    watched = _watched(registry)

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {access.keys['hr.user']}") as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool("explorer_read", {})

    assert str(raised.value) == "Choose a search hit, an entity or a document to read."
    assert [error for _, error in _explorer_refusals(registry)] == [None, "HarborValidationError"]
    assert watched.decided() == [("explorer_read", AccessDecision.INVALID_REQUEST)]
    assert watched.counted() == {(UNKNOWN_TOOL, ToolCallStatus.REFUSED.value): 1}


class _ForbiddenAudit(McpAuditLog):
    """An audit trail in a file this process may not write."""

    def start(self, *_: object, **__: object) -> str:
        """Fail as the operating system does, with the file's path in the error."""
        raise PermissionError(13, "Permission denied", f"/srv/{CANARY_QUERY}.jsonl")


@pytest.mark.parametrize(
    ("tenant", "failure", "audit", "error"),
    [
        (TENANT_B, None, McpAuditLog, NOT_FOUND_TEXT),
        (
            TENANT_A,
            HarborAuthorizationUnavailableError(CANARY_QUERY),
            McpAuditLog,
            UNAVAILABLE_TEXT,
        ),
        (TENANT_A, None, _ForbiddenAudit, "Error calling tool 'vector_search'"),
    ],
    ids=["refused", "outage", "audit_file_forbidden"],
)
async def test_explorer_opened_with_a_query_shows_only_fixed_error_texts(
    tenant: str, failure: Exception | None, audit: type[McpAuditLog], error: str
) -> None:
    """The view opened with a query that fails names the refusal, never the error's own text.

    Kills: an error raised on the server, such as an audit file it may not write, shown to
    the client with its path in the view's state.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    retrieval = RecordingRetrieval()
    retrieval.failure = failure
    app, registry = _explorer_app(access, VectorSearchTool(reader=retrieval))
    registry.audit = audit()

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {access.keys['hr.user']}") as client:
            opened = await client.call_tool(EXPLORER_OPEN, {"query": "harbor", "tenant_id": tenant})

    assert opened.structured_content is not None
    assert opened.structured_content["state"]["error"] == error
    assert CANARY_QUERY not in _whole(opened)


def _audits_what_was_sent(registry: McpServer, arguments: Mapping[str, object]) -> bool:
    """Tell whether the one audited attempt holds the hash of ``arguments``, not of none."""
    trail = McpAuditLog()
    for sent in (arguments, {}):
        trail.start("any", dict(sent), principal_id="any")
    expected, of_none = (entry["arguments_sha256"] for entry in trail.entries)
    (audited,) = [
        entry["arguments_sha256"]
        for entry in registry.audit.entries
        if entry["event"] == "tool_invocation_attempted"
    ]
    return audited == expected and (not arguments or audited != of_none)


def _explorer_refusals(registry: McpServer) -> list[tuple[object, object]]:
    """Return the principal and error type of each audit record, in order."""
    return [(entry["principal_id"], entry.get("error_type")) for entry in registry.audit.entries]


async def test_explorer_answers_a_tenantless_call_during_an_outage_as_unavailable() -> None:
    """A tenantless Explorer call during a permissions outage is refused as unavailable.

    The session opens, the refusal is audited under the unauthenticated principal, counted
    as an error and recorded as an ``unavailable`` decision, as ``/mcp`` treats it, and no
    search runs.

    Kills: the Explorer catching only ``HarborAuthError`` while it finds the caller's
    tenant, so an outage escapes unaudited and masked; an outage found while finding the
    tenant left out of the tool-call errors and the decision records, which hides it from
    the error alert; and the call audited as if it had sent no argument.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = _explorer_app(access, VectorSearchTool(reader=retrieval))
    watched = _watched(registry)
    access.store.fail = True

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {access.keys['hr.user']}") as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(EXPLORER_SEARCH, {"query": CANARY_QUERY})

    assert str(raised.value) == UNAVAILABLE_TEXT
    assert retrieval.requests == []
    assert _explorer_refusals(registry) == [
        ("unauthenticated", None),
        ("unauthenticated", "HarborAuthorizationUnavailableError"),
    ]
    assert _audits_what_was_sent(registry, {"query": CANARY_QUERY})
    assert CANARY_QUERY not in json.dumps(registry.audit.entries)
    assert watched.decided() == [(EXPLORER_SEARCH, AccessOutcome.UNAVAILABLE)]
    assert watched.counted() == {(UNKNOWN_TOOL, ToolCallStatus.ERROR.value): 1}


@pytest.mark.parametrize("arguments", [{}, {"tenant_id": TENANT_A}], ids=["tenantless", "typed"])
async def test_explorer_refuses_the_owner_token(arguments: Mapping[str, object]) -> None:
    """The owner token opens the Explorer's session and every search it makes is refused.

    Kills: the owner token reading data through the Explorer, with or without a typed
    tenant.
    """
    pytest.importorskip("prefab_ui")
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = _explorer_app(
        access, VectorSearchTool(reader=retrieval), owner_token=OWNER_TOKEN
    )

    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {OWNER_TOKEN}") as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool("explorer_search", {"query": "harbor", **arguments})

    assert str(raised.value) == UNAUTHENTICATED_TEXT
    assert retrieval.requests == []
    assert ("unauthenticated", "HarborAuthError") in _explorer_refusals(registry)
    assert {principal for principal, _ in _explorer_refusals(registry)} == {"unauthenticated"}
