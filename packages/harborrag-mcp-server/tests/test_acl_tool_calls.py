"""MCP tool calls run under the access context the engine opens for the verified key.

The registry resolves the caller from the key, asks ``AccessService.check_request`` for the
tool's action and the named tenant, and injects the resolved tenant. Refusals reach clients
as ``"<outcome>: <fixed message>"``. Identity and rejection tests run over the real
streamable-HTTP transport, because the in-memory MCP client skips bearer authentication.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from types import SimpleNamespace

import httpx
import pytest
from acl_support import (
    BASE_URL,
    KEY_ENVIRONMENT,
    MCP_PATH,
    RECORDING_PROBE,
    CanaryAccess,
    RecordingRetrieval,
    RecordingTool,
    canary_access,
    mcp_client,
    raw_initialize,
    reader_context,
    same_key_other_secret,
    served_app,
)
from fastmcp.exceptions import ToolError

import harborrag_mcp_server.server.server as server_module
from harborrag_core.contracts.access import CallerSummary
from harborrag_core.contracts.errors import (
    ClosedUnderAclError,
    GraphSearchClosedError,
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    TenantRequiredError,
)
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.schemas.ids import SourceId, TenantId, new_grant_id
from harborrag_core.security import AccessContext
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    TENANT_A,
    TENANT_B,
    CanaryGrant,
    CanaryGroup,
    CanaryKey,
)
from harborrag_core.security.context import AccessScope, ScopeCoverage
from harborrag_core.security.grants import CallerAccess, CallerKind, Grant, GrantRole, ResourceRef
from harborrag_engine.security import AccessRequest, AccessService, AccessServiceOptions
from harborrag_engine.tools.access_arguments import CALLER_ONLY_TOOLS
from harborrag_engine.tools.retrieval_inputs import TENANT_PROPERTY
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfiguration, McpConfigurationStore
from harborrag_mcp_server.server import McpServer, _tool_handler, call_tool
from harborrag_mcp_server.server.access_refusals import refusal_status, refusal_text

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

UNAVAILABLE_TEXT = "unavailable: permissions could not be read; retry later"
NOT_FOUND_TEXT = "not_found: not found"
TENANT_REQUIRED_TEXT = "tenant_required: tenant_id is required"
UNKNOWN_TENANT = "CANARY-NOPE"
OWNER_TOKEN = "owner-token-for-tests-at-least-32-bytes-long"
PAST_CACHE_TTL = 61
CALL_ROUTE = "/api/tools/call"
CATALOG_ROUTE = "/api/tools"
WORKFLOW_KEY = "workflow.service"
WORKFLOW_GROUP = "Workflow-Service"
SECOND_SERVICE_KEY = "workflow.second"
"""A second service key of the workflow group, so of the same principal."""


def _bearer(key: str) -> str:
    return f"Bearer {key}"


def _recording_app(access: CanaryAccess) -> tuple[object, McpServer, RecordingTool]:
    """Serve only the recording probe over ``access``."""
    recording = RecordingTool()
    app, registry = served_app(access, tools=[recording])
    return app, registry, recording


async def _playground(
    app: object, key: str, name: str, arguments: Mapping[str, object]
) -> httpx.Response:
    """Call one tool through the Tool Playground route."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url=BASE_URL,
    ) as http:
        return await http.post(
            CALL_ROUTE,
            headers={"Authorization": _bearer(key)},
            json={"name": name, "arguments": dict(arguments)},
        )


async def _caller(access: CanaryAccess, key_name: str) -> CallerAccess:
    return await access.service.context_for_key(access.keys[key_name])


async def _all_tenants_caller(access: CanaryAccess) -> CallerAccess:
    """Build acl.admin's caller with one grant over every tenant, as the engine tests do."""
    base = await _caller(access, "acl.admin")
    every_tenant = Grant(
        new_grant_id(),
        access.store.group_id("ACL-Admins"),
        ResourceRef(TenantId(TENANT_A), all_tenants=True),
        GrantRole.ADMIN,
    )
    return CallerAccess(
        caller=base.caller,
        key_id=base.key_id,
        group_ids=base.group_ids,
        grants=(every_tenant,),
        key_expires_at=base.key_expires_at,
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


async def test_handler_receives_the_verified_caller_over_streamable_http() -> None:
    """The tool sees the caller the key check resolved, carried on its invocation context.

    Kills: a handler that resolves the identity again from token claims.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            await client.call_tool(RECORDING_PROBE, {})

    assert recording.contexts[0].caller == await _caller(access, "hr.user")


async def test_store_outage_fails_tool_calls_as_unavailable() -> None:
    """A key first seen during a store outage opens a session whose calls answer unavailable.

    Kills: an outage reported as ``unauthenticated``, and the tool run without a caller.
    """
    access = canary_access()
    access.store.fail = True
    app, registry, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["eng.user"])) as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(RECORDING_PROBE, {})

    assert str(raised.value) == UNAVAILABLE_TEXT
    assert recording.contexts == []
    assert registry.audit.entries[-1]["principal_id"] == "unauthenticated"
    assert registry.audit.entries[-1]["error_type"] == "HarborAuthorizationUnavailableError"


async def test_playground_call_builds_the_same_context_as_mcp() -> None:
    """The Tool Playground runs a call under the same caller and access context as MCP.

    Kills: the playground building its own context.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)
    key = access.keys["hr.user"]

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(key)) as client:
            await client.call_tool(RECORDING_PROBE, {})
        response = await _playground(app, key, RECORDING_PROBE, {})

    assert response.status_code == 200
    over_mcp, over_playground = recording.contexts
    assert (over_playground.access, over_playground.caller) == (over_mcp.access, over_mcp.caller)
    assert recording.arguments[1] == recording.arguments[0]


async def test_playground_other_and_unknown_tenant_are_identical_404() -> None:
    """An existing tenant outside the grants answers exactly as a tenant that does not exist.

    Kills: an existing tenant answered differently from a missing one, and the old 403
    tenant refusal.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)
    key = access.keys["hr.user"]

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        other = await _playground(app, key, RECORDING_PROBE, {"tenant_id": TENANT_B})
        unknown = await _playground(app, key, RECORDING_PROBE, {"tenant_id": UNKNOWN_TENANT})

    assert other.status_code == unknown.status_code == 404
    assert other.json() == unknown.json() == {"error": NOT_FOUND_TEXT}
    assert recording.contexts == []


async def test_playground_refusal_statuses() -> None:
    """Each refusal keeps its own status: a missing tenant is 400, an outage is 503.

    The caller over every tenant comes from a grant seeded in the store, so the real
    key check resolves it.

    Kills: every refusal collapsed to one status, which would hide an outage behind 404.
    """
    access = canary_access()
    _seed_all_tenants_grant(access, "Engineering")
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        unnamed = await _playground(app, access.keys["eng.user"], RECORDING_PROBE, {})
        access.store.fail = True
        outage = await _playground(app, access.keys["tenantb.user"], RECORDING_PROBE, {})

    assert (unnamed.status_code, unnamed.json()) == (400, {"error": TENANT_REQUIRED_TEXT})
    assert (outage.status_code, outage.json()) == (503, {"error": UNAVAILABLE_TEXT})
    assert recording.contexts == []


async def test_playground_refuses_a_token_without_a_caller() -> None:
    """The static owner token administers the server but runs no tool on the playground.

    Kills: the owner token falling back to a tenant or a scope of its own.
    """
    access = canary_access()
    recording = RecordingTool()
    app, _ = served_app(access, tools=[recording], owner_token=OWNER_TOKEN)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        response = await _playground(app, OWNER_TOKEN, RECORDING_PROBE, {"tenant_id": TENANT_A})

    assert (response.status_code, response.json()) == (
        403,
        {"error": "tool calls need a HarborRAG key"},
    )
    assert recording.contexts == []


async def test_caller_without_tenant_gets_own_tenant_scope() -> None:
    """A call that names no tenant runs in the caller's tenant with the caller's own scope.

    Kills: scope ``None``, the system or whole-tenant scope, and a missing tenant injection.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            await client.call_tool(RECORDING_PROBE, {"query": "q"})

    assert recording.contexts[0].access == AccessContext(
        principal_id=f"user:{access.store.user_id('hr.user')}",
        tenant_id=TenantId(TENANT_A),
        scope=AccessScope(
            tenant_id=TenantId(TENANT_A),
            coverage=ScopeCoverage.PARTIAL,
            source_ids=frozenset(
                {SourceId("src_canary_employees"), SourceId("src_canary_recruiting")}
            ),
        ),
    )
    assert recording.arguments[0]["tenant_id"] == TENANT_A


async def test_tenant_b_as_tool_argument_is_not_found_and_reads_nothing() -> None:
    """Naming another tenant answers exactly as naming one that does not exist.

    Kills: the tenant argument trusted, and an existing tenant told apart from an unknown one.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = served_app(access, tools=[VectorSearchTool(reader=retrieval)])

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            texts = []
            for tenant in (TENANT_B, UNKNOWN_TENANT):
                with pytest.raises(ToolError) as raised:
                    await client.call_tool("vector_search", {"query": "q", "tenant_id": tenant})
                texts.append(str(raised.value))

    assert texts == [NOT_FOUND_TEXT, NOT_FOUND_TEXT]
    assert retrieval.requests == []
    last = registry.audit.entries[-1]
    assert last["error_type"] == "HarborNotFoundError"
    assert last["principal_id"] == f"user:{access.store.user_id('hr.user')}"


async def test_forged_tenant_never_reaches_the_mismatch_message() -> None:
    """Every data tool of the catalog refuses another tenant as not found, before it runs.

    Kills: a legacy tenant mismatch check still reachable by a caller.
    """
    access = canary_access()
    app, registry = served_app(access)
    data_tools = [spec.name for spec in registry.list_tools() if spec.name not in CALLER_ONLY_TOOLS]

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            texts = {}
            for name in data_tools:
                result = await client.call_tool(name, {"tenant_id": TENANT_B}, raise_on_error=False)
                texts[name] = result.content[0].text  # type: ignore[union-attr]

    assert len(data_tools) >= 4
    assert all("does not match" not in text for text in texts.values())
    assert texts == dict.fromkeys(data_tools, NOT_FOUND_TEXT)


async def test_tenant_header_is_ignored() -> None:
    """A tenant header changes nothing: the call runs in the caller's own tenant.

    Kills: a tenant read from request headers.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(
            app, _bearer(access.keys["hr.user"]), headers={"X-Tenant-Id": TENANT_B}
        ) as client:
            await client.call_tool(RECORDING_PROBE, {})

    assert recording.arguments[0]["tenant_id"] == TENANT_A
    assert recording.contexts[0].access.tenant_id == TENANT_A


async def test_identity_arguments_are_refused_before_the_tool_runs() -> None:
    """An identity argument is refused by the tool's schema, and no retrieval runs.

    Kills: a relaxed ``additionalProperties``.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, _ = served_app(access, tools=[VectorSearchTool(reader=retrieval)])

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            with pytest.raises(ToolError, match="do not match the tool schema"):
                await client.call_tool("vector_search", {"query": "q", "user_id": "usr_x"})

    assert retrieval.requests == []


async def test_migrated_all_tenants_key_naming_another_tenant_is_not_found() -> None:
    """A key migration 0055 moved off ``"*"`` reads its own tenant whole and no other.

    Kills: the legacy ``"*"`` path, which read every tenant.
    """
    corpus = dataclasses.replace(
        CANARY_CORPUS,
        groups=(*CANARY_CORPUS.groups, CanaryGroup("mcp-legacy-owner", TENANT_A)),
        grants=(*CANARY_CORPUS.grants, CanaryGrant("mcp-legacy-owner", GrantRole.READER, TENANT_A)),
        keys=(
            *CANARY_CORPUS.keys,
            CanaryKey("legacy.mcp", CallerKind.SERVICE, TENANT_A, ("mcp-legacy-owner",)),
        ),
    )
    access = canary_access(corpus)
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["legacy.mcp"])) as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(RECORDING_PROBE, {"tenant_id": TENANT_B})
            await client.call_tool(RECORDING_PROBE, {})

    assert str(raised.value) == NOT_FOUND_TEXT
    (context,) = recording.contexts
    assert context.access.scope == AccessScope.whole_tenant(TenantId(TENANT_A))


async def test_all_mode_caller_must_name_a_tenant() -> None:
    """A caller over every tenant gets no tenant picked for it, and reaches the one it names.

    Kills: picking a tenant for a caller over every tenant.
    """
    access = canary_access()
    recording = RecordingTool()
    registry = McpServer(tools=[recording], audit=McpAuditLog(), access=access.service)
    caller = await _all_tenants_caller(access)

    async def callers() -> CallerAccess:
        return caller

    with pytest.raises(TenantRequiredError):
        await registry.call_tool(RECORDING_PROBE, {}, caller=caller)
    with pytest.raises(ToolError) as raised:
        await _tool_handler(registry, RECORDING_PROBE, callers)()
    await registry.call_tool(RECORDING_PROBE, {"tenant_id": TENANT_B}, caller=caller)

    assert str(raised.value) == TENANT_REQUIRED_TEXT
    (context,) = recording.contexts
    assert context.access.scope == AccessScope.whole_tenant(TenantId(TENANT_B))


async def test_no_group_caller_gets_a_nothing_scope() -> None:
    """A key without groups reads nothing, and is not promoted to its whole tenant.

    Kills: an empty grant list promoted to the whole tenant.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["nogroup.user"])) as client:
            await client.call_tool(RECORDING_PROBE, {})

    scope = recording.contexts[0].access.scope
    assert scope is not None
    assert scope.coverage is ScopeCoverage.NOTHING


async def test_call_without_a_caller_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry call with neither a caller nor a trusted context is refused, facade included.

    Kills: ``_admit``'s fallback context, which ran the tool for the named tenant.
    """
    monkeypatch.setattr(server_module, "_default_audit_log", McpAuditLog())
    access = canary_access()
    recording = RecordingTool()
    registry = McpServer(tools=[recording], audit=McpAuditLog(), access=access.service)

    with pytest.raises(HarborAuthError):
        await registry.call_tool(RECORDING_PROBE, {"tenant_id": TENANT_A})
    with pytest.raises(HarborAuthError):
        await call_tool("vector_search", {"query": "q", "tenant_id": TENANT_A})

    assert recording.contexts == []


async def test_per_tenant_configuration_follows_the_resolved_tenant() -> None:
    """A tool disabled for the caller's tenant is refused when the call names no tenant.

    Kills: configuration resolved for no tenant or for the argument.
    """
    access = canary_access()
    app, registry, recording = _recording_app(access)
    registry.configuration = McpConfigurationStore(
        path=registry.configuration.path,  # type: ignore[union-attr]
        configuration=McpConfiguration.model_validate(
            {"tenants": {TENANT_A: {"tools": {RECORDING_PROBE: {"enabled": False}}}}}
        ),
        specs=[tool.spec for tool in registry.tools or ()],
        audit=registry.audit,
        environment={},
    )

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            with pytest.raises(ToolError, match="recording_probe is disabled"):
                await client.call_tool(RECORDING_PROBE, {})

    assert recording.contexts == []


async def test_unknown_tool_is_refused_and_audited_under_its_caller() -> None:
    """A tool name the registry does not know is refused before any access read, and audited.

    Kills: an unknown tool refused without an audit record, which hides a caller probing
    for tools.
    """
    access = canary_access()
    registry = McpServer(tools=[RecordingTool()], audit=McpAuditLog(), access=access.service)
    hr = await _caller(access, "hr.user")

    with pytest.raises(ValueError, match="Unknown MCP tool: no_such_tool"):
        await registry.call_tool("no_such_tool", {"tenant_id": TENANT_B}, caller=hr)

    last = registry.audit.entries[-1]
    assert (last["tool"], last["error_type"]) == ("no_such_tool", "ValueError")
    assert last["principal_id"] == hr.caller.principal_id
    assert access.store.calls["locate"] == 0


class _RecordingProvider:
    """A configuration provider that keeps each tenant it is asked about in ``tenants``."""

    def __init__(self) -> None:
        self.tenants: list[str] = []

    async def effective(self, tenant_id: str, level: object) -> object:
        """Record ``tenant_id`` and answer with no override."""
        del level
        self.tenants.append(tenant_id)
        return SimpleNamespace(override=lambda key: None)


async def test_tenant_top_k_override_is_read_only_for_the_resolved_tenant() -> None:
    """The tenant ``top_k`` override is read after the access decision, for its tenant only.

    Kills: the override read before the decision, for a tenant the caller cannot reach.
    """
    access = canary_access()
    provider = _RecordingProvider()
    registry = McpServer(
        tools=[VectorSearchTool(reader=RecordingRetrieval())],
        audit=McpAuditLog(),
        access=access.service,
        config_provider=provider,  # type: ignore[arg-type]
    )
    hr = await _caller(access, "hr.user")

    with pytest.raises(HarborNotFoundError):
        await registry.call_tool("vector_search", {"query": "q", "tenant_id": TENANT_B}, caller=hr)
    refused = list(provider.tenants)
    await registry.call_tool("vector_search", {"query": "q"}, caller=hr)

    assert refused == []
    assert provider.tenants == [TENANT_A]


async def test_whoami_matches_the_caller_summary_and_drops_recruitment_within_60_seconds() -> None:
    """``whoami`` returns the caller summary, current within the 60 second cache.

    Kills: whoami reading a stale or uncached store, and whoami cached beyond the TTL.
    """
    access = canary_access()
    app, _ = served_app(access)
    key = access.keys["hr.user"]
    hr_group = access.store.group_id("HR")
    recruitment = access.store.group_id("Recruitment")

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(key)) as client:
            first = (await client.call_tool("whoami", {})).structured_content
            expected = CallerSummary.from_access(await access.service.context_for_key(key))
            access.store.remove_member("hr.user", "Recruitment")
            access.clock.advance(59)
            cached = (await client.call_tool("whoami", {})).structured_content
            access.clock.advance(2)
            current = (await client.call_tool("whoami", {})).structured_content

    assert first == expected.model_dump(mode="json")
    assert sorted(first["group_ids"]) == sorted([hr_group, recruitment])  # type: ignore[index]
    assert cached == first
    assert current["group_ids"] == [hr_group]  # type: ignore[index]
    assert all(grant["group_id"] != recruitment for grant in current["grants"])  # type: ignore[index]


async def test_whoami_needs_no_tenant_for_any_caller() -> None:
    """A caller over every tenant and a caller without groups both get their summary.

    Kills: whoami put behind ``check_request``.
    """
    access = canary_access()
    registry = McpServer(audit=McpAuditLog(), access=access.service)
    callers = [await _all_tenants_caller(access), await _caller(access, "nogroup.user")]

    results = [await registry.call_tool("whoami", {}, caller=caller) for caller in callers]

    assert results == [
        CallerSummary.from_access(caller).model_dump(mode="json") for caller in callers
    ]


@pytest.mark.parametrize(
    ("error", "text", "status"),
    [
        pytest.param(
            HarborAuthError("CANARY-TENANT-B secret"),
            "unauthenticated: invalid API key",
            401,
            id="unauthenticated",
        ),
        pytest.param(
            HarborNotFoundError("CANARY-TENANT-B secret"), NOT_FOUND_TEXT, 404, id="not_found"
        ),
        pytest.param(
            HarborAuthError("CANARY-TENANT-B secret", forbidden=True),
            "forbidden: forbidden",
            403,
            id="forbidden",
        ),
        pytest.param(
            GraphSearchClosedError("CANARY-TENANT-B secret"),
            "forbidden: forbidden",
            403,
            id="graph_closed",
        ),
        pytest.param(
            HarborAuthorizationUnavailableError("CANARY-TENANT-B secret"),
            UNAVAILABLE_TEXT,
            503,
            id="unavailable",
        ),
        pytest.param(
            TenantRequiredError("CANARY-TENANT-B secret"),
            TENANT_REQUIRED_TEXT,
            400,
            id="tenant_required",
        ),
        pytest.param(ClosedUnderAclError(), "forbidden: forbidden", 403, id="closed_under_acl"),
        pytest.param(
            ExceptionGroup("task group", [HarborNotFoundError("CANARY-TENANT-B secret")]),
            NOT_FOUND_TEXT,
            404,
            id="in_a_group",
        ),
    ],
)
async def test_refusal_text_never_carries_the_error_message(
    error: Exception, text: str, status: int
) -> None:
    """Each refusal reads as its outcome and a fixed message, never the error's own text.

    Kills: ``str(exc)`` reaching the client, and two outcomes sharing one status.
    """
    assert refusal_text(error) == text
    assert "CANARY" not in refusal_text(error)
    assert refusal_status(error) == status


@pytest.mark.parametrize(
    ("failure", "text", "status"),
    [
        pytest.param(
            ExceptionGroup("task group", [HarborNotFoundError("CANARY-TENANT-B secret")]),
            NOT_FOUND_TEXT,
            404,
            id="in_a_group",
        ),
        pytest.param(ClosedUnderAclError(), "forbidden: forbidden", 403, id="closed_under_acl"),
    ],
)
async def test_access_refusal_raised_inside_a_tool_reaches_clients_as_its_refusal(
    failure: Exception, text: str, status: int
) -> None:
    """A refusal raised inside a tool answers as that refusal over MCP and in the playground.

    Kills: a transport that classifies refusals by an exception type tuple, which misses a
    refusal inside a ``TaskGroup``'s group and answers it as an internal error; and a
    closed listing reported as ``backend_unavailable`` or as an internal error.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    retrieval.failure = failure
    app, _ = served_app(access, tools=[VectorSearchTool(reader=retrieval)])

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool("vector_search", {"query": "q"})
        playground = await _playground(app, access.keys["hr.user"], "vector_search", {"query": "q"})

    assert str(raised.value) == text
    assert (playground.status_code, playground.json()) == (status, {"error": text})
    assert len(retrieval.requests) == 2


async def test_a_refusal_group_raised_while_resolving_the_caller_is_refused_and_audited() -> None:
    """A group holding an access error from the caller source answers as its refusal.

    Kills: a transport that classifies the caller's refusal by an exception type tuple,
    which lets the group escape unaudited as an internal error.
    """
    access = canary_access()
    recording = RecordingTool()
    registry = McpServer(tools=[recording], audit=McpAuditLog(), access=access.service)

    async def callers() -> CallerAccess:
        raise ExceptionGroup(
            "task group", [HarborAuthorizationUnavailableError("CANARY-TENANT-B secret")]
        )

    with pytest.raises(ToolError) as raised:
        await _tool_handler(registry, RECORDING_PROBE, callers)()

    assert str(raised.value) == UNAVAILABLE_TEXT
    last = registry.audit.entries[-1]
    assert (last["principal_id"], last["error_type"]) == ("unauthenticated", "ExceptionGroup")
    assert recording.contexts == []


class _GroupedRefusals(AccessService):
    """An access service whose request check raises its not-found refusal inside a group."""

    async def check_request(self, access: CallerAccess, request: AccessRequest) -> AccessContext:
        """Refuse every request with a group that holds a not-found refusal."""
        del access, request
        raise ExceptionGroup("task group", [HarborNotFoundError("CANARY-TENANT-B secret")])


async def test_a_refusal_group_from_the_access_check_is_refused_and_audited() -> None:
    """A group holding the access check's refusal answers and is audited as that refusal.

    Kills: the registry or the catalog route classifying the access check's refusal by an
    exception type tuple, which leaves a refused tool call out of the audit trail and
    answers the catalog with an internal error.
    """
    base = canary_access()
    access = dataclasses.replace(
        base,
        service=_GroupedRefusals(
            base.store,
            AccessServiceOptions(environment=KEY_ENVIRONMENT),
            clock=base.clock.wall,
            monotonic=base.clock.monotonic,
        ),
    )
    app, registry, recording = _recording_app(access)
    key = access.keys["hr.user"]

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(key)) as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(RECORDING_PROBE, {})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url=BASE_URL,
        ) as http:
            catalog = await http.get(CATALOG_ROUTE, headers={"Authorization": _bearer(key)})

    hr = await _caller(access, "hr.user")
    assert str(raised.value) == NOT_FOUND_TEXT
    assert (catalog.status_code, catalog.json()) == (404, {"error": NOT_FOUND_TEXT})
    assert [
        entry["principal_id"]
        for entry in registry.audit.entries
        if entry.get("error_type") == "ExceptionGroup"
    ] == [hr.caller.principal_id]
    assert recording.contexts == []


async def test_wildcard_tenant_is_refused_as_invalid_before_the_access_check() -> None:
    """``"*"`` is not a tenant: it is refused as an invalid argument before any access read.

    Kills: ``"*"`` reaching ``check_request`` as a literal tenant, and the refusal masked by
    the transport.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(RECORDING_PROBE, {"tenant_id": "*"})
        playground = await _playground(
            app, access.keys["hr.user"], RECORDING_PROBE, {"tenant_id": "*"}
        )

    assert str(raised.value) == "tenant_id must name one tenant, not *"
    assert (playground.status_code, playground.json()) == (
        422,
        {"error": "tenant_id must name one tenant, not *"},
    )
    assert access.store.calls["locate"] == 0
    assert recording.contexts == []


@pytest.mark.parametrize(
    ("tenant", "message"),
    [
        pytest.param("t" * 129, "tenant_id must be at most 128 characters", id="over-long"),
        pytest.param(f"{TENANT_B}\x00", TENANT_ID_CHARACTER_MESSAGE, id="nul"),
        pytest.param(f"{TENANT_B}\n", TENANT_ID_CHARACTER_MESSAGE, id="trailing-newline"),
        pytest.param("t" * 129 + "\x00", TENANT_ID_CHARACTER_MESSAGE, id="over-long-with-nul"),
        pytest.param(f"{TENANT_B}\u2028", TENANT_ID_CHARACTER_MESSAGE, id="line-separator"),
        pytest.param(f"{TENANT_B}\u200b", TENANT_ID_CHARACTER_MESSAGE, id="zero-width-space"),
        pytest.param(f" {TENANT_B} ", TENANT_ID_CHARACTER_MESSAGE, id="padded"),
        pytest.param("CANARY TENANT-B", TENANT_ID_CHARACTER_MESSAGE, id="inner-space"),
    ],
)
async def test_tenant_argument_is_capped_and_free_of_refused_characters(
    tenant: str, message: str
) -> None:
    """A tenant over the advertised 128 characters, or with a refused character, is refused.

    The key reaches every tenant, so a tenant that got through would be looked up.

    Kills: ``maxLength`` dropped from the schema; a longer tenant, or one holding a NUL
    that PostgreSQL answers as an outage, reaching the access check; padding, a trailing
    control character or a line separator stripped away instead of refused, as HTTP
    refuses it; a format character such as a zero-width space let through.
    """
    access = canary_access()
    _seed_all_tenants_grant(access, "HR")
    app, _, recording = _recording_app(access)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool(RECORDING_PROBE, {"tenant_id": tenant})

    assert TENANT_PROPERTY["maxLength"] == 128
    assert str(raised.value) == message
    assert access.store.calls["locate"] == 0
    assert recording.contexts == []


async def test_trusted_context_runs_its_own_tenant_whatever_the_argument() -> None:
    """A trusted in-process context runs with or without a tenant argument, in its tenant.

    Kills: a run-time tenant comparison left in the registry or the invoker, which refuses
    a call that names no tenant.
    """
    recording = RecordingTool()
    registry = McpServer(tools=[recording], audit=McpAuditLog())

    await registry.call_tool(RECORDING_PROBE, {}, context=reader_context("tenant-1"))
    await registry.call_tool(
        RECORDING_PROBE, {"tenant_id": "tenant-2"}, context=reader_context("tenant-1")
    )

    assert [arguments["tenant_id"] for arguments in recording.arguments] == [
        "tenant-1",
        "tenant-1",
    ]


async def _on_session(
    app: object, key: str, session_id: str, message: Mapping[str, object]
) -> httpx.Response:
    """Send one JSON-RPC message on an open MCP session, outside any MCP client.

    An MCP client opens a new session when its own answers 404, which would hide a
    session the server ended, so the session tests speak to the server directly.
    """
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url=BASE_URL,
    ) as http:
        return await http.post(
            MCP_PATH,
            headers={
                "Authorization": _bearer(key),
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Mcp-Session-Id": session_id,
                "Mcp-Protocol-Version": "2025-06-18",
            },
            json=dict(message),
        )


async def _post_ping(app: object, key: str, session_id: str) -> httpx.Response:
    """Send a JSON-RPC ping on an open MCP session."""
    return await _on_session(app, key, session_id, {"jsonrpc": "2.0", "id": 7, "method": "ping"})


async def _open_session(app: object, key: str) -> str:
    """Initialize an MCP session for ``key`` and return its ID."""
    opened = await raw_initialize(app, _bearer(key))
    assert opened.status_code == 200
    session_id = opened.headers["mcp-session-id"]
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert (await _on_session(app, key, session_id, initialized)).status_code == 202
    return session_id


async def _probe_on_session(app: object, key: str, session_id: str) -> tuple[int, str | None]:
    """Call the recording probe on an open session; return the status and any error text."""
    response = await _on_session(
        app,
        key,
        session_id,
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": RECORDING_PROBE, "arguments": {}},
        },
    )
    if response.status_code != 200:
        return response.status_code, None
    data = next(line for line in response.text.splitlines() if line.startswith("data: "))
    result = json.loads(data.removeprefix("data: "))["result"]
    return 200, result["content"][0]["text"] if result.get("isError") else None


async def test_open_session_answers_unavailable_through_an_outage_and_recovers() -> None:
    """A session opened before an outage gets the unavailable answer, then works again.

    The session is bound to the presented key, so the token made while the store is down
    still owns it. Every call goes to the one session the key opened.

    Kills: a session bound to the principal, which ends with 404 "Session not found" when
    the outage token has no principal.
    """
    access = canary_access()
    app, _, recording = _recording_app(access)
    key = access.keys["hr.user"]

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        session_id = await _open_session(app, key)
        healthy = await _probe_on_session(app, key, session_id)
        access.store.fail = True
        access.clock.advance(PAST_CACHE_TTL)
        outage = await _probe_on_session(app, key, session_id)
        access.store.fail = False
        recovered = await _probe_on_session(app, key, session_id)

    assert [healthy, outage, recovered] == [(200, None), (200, UNAVAILABLE_TEXT), (200, None)]
    assert len(recording.contexts) == 2


async def test_session_opened_during_an_outage_works_after_recovery() -> None:
    """A session opened while the store is down serves calls once the store is back.

    Kills: a session bound to the principal, which the outage token could not name.
    """
    access = canary_access()
    access.store.fail = True
    app, _, recording = _recording_app(access)
    key = access.keys["eng.user"]

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        session_id = await _open_session(app, key)
        outage = await _probe_on_session(app, key, session_id)
        access.store.fail = False
        recovered = await _probe_on_session(app, key, session_id)

    assert [outage, recovered] == [(200, UNAVAILABLE_TEXT), (200, None)]
    (context,) = recording.contexts
    assert context.caller == await _caller(access, "eng.user")


async def test_outage_does_not_let_another_secret_join_a_session() -> None:
    """During an outage, the key's ID with another secret cannot use the key's session.

    The store cannot check the secret then, so the session binding is the only check left
    beside the session ID.

    Kills: a session bound to the key ID alone, which lets anyone who knows a key ID and a
    session ID join or end that session while the store is down.
    """
    access = canary_access()
    app, _, _ = _recording_app(access)
    key = access.keys["hr.user"]
    forged = same_key_other_secret(key)

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        session_id = await _open_session(app, key)
        healthy = await _post_ping(app, key, session_id)
        access.store.fail = True
        access.clock.advance(PAST_CACHE_TTL)
        joined = await _post_ping(app, forged, session_id)
        owned = await _post_ping(app, key, session_id)

    assert healthy.status_code == 200
    assert joined.status_code == 404
    assert owned.status_code == 200


@pytest.mark.parametrize("store", ["healthy", "down"])
async def test_another_key_of_the_same_principal_cannot_use_a_keys_session(store: str) -> None:
    """A second key of the first key's principal gets 404 on the first key's session.

    Both service keys belong to one group, so they share a principal. The session is bound
    to the presented key, so the second key is refused whether or not the store answers,
    and the first key keeps its session.

    Kills: a session bound to the caller's principal, which lets every key of a principal
    join or end the others' sessions, and a constant binding, which lets any key in.
    """
    second = CanaryKey(SECOND_SERVICE_KEY, CallerKind.SERVICE, TENANT_A, (WORKFLOW_GROUP,))
    access = canary_access(dataclasses.replace(CANARY_CORPUS, keys=(*CANARY_CORPUS.keys, second)))
    principals = {
        (await _caller(access, name)).caller.principal_id
        for name in (WORKFLOW_KEY, SECOND_SERVICE_KEY)
    }
    app, _, _ = _recording_app(access)
    first_key = access.keys[WORKFLOW_KEY]

    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        session_id = await _open_session(app, first_key)
        if store == "down":
            access.store.fail = True
            access.clock.advance(PAST_CACHE_TTL)
        joined = await _post_ping(app, access.keys[SECOND_SERVICE_KEY], session_id)
        owned = await _post_ping(app, first_key, session_id)

    assert len(principals) == 1
    assert joined.status_code == 404
    assert owned.status_code == 200
