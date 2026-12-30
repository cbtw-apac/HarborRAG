"""HTTP and MCP over one canary world, as the root parity tests drive them.

The same requests, comparisons and admin steps serve three worlds: the embedded search
world, the live world on the disposable PostgreSQL and Qdrant, and a running stack;
``parity_worlds`` opens them. A raw key is never printed: every mapping that holds one is
left out of each repr, and no failure message names one. Import this module from test
modules only, after the root ACL ``conftest.py`` has put the app's and the MCP server's
test directories on ``sys.path``.

Typical usage example:

    async with surfaces.serve() as served:
        response = await served.http(bearer(surfaces.keys["eng.user"]), HttpRequest("GET", ME_PATH))
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol, assert_never

import httpx
from fastmcp import Client
from fastmcp.client.client import CallToolResult
from fastmcp.client.transports import StreamableHttpTransport
from mcp.types import TextContent

from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    UNAVAILABLE_MESSAGE,
)
from harborrag_app.api.auth.tenancy import TENANT_HEADER
from harborrag_core.contracts.access import AccessOutcome
from harborrag_core.security.canary_corpus import CANARY_CORPUS, PROJECT_A, CanaryCorpus
from harborrag_core.security.grants import GrantRole

SEARCH_PATH = "/v1/search"
ME_PATH = "/v1/me"
SEARCH_TOOL = "vector_search"
WHOAMI_TOOL = "whoami"
HR_GROUP = "HR"
MIGRATED_GROUP = "mcp-legacy-all"
KEY_NAMES = tuple(key.name for key in CANARY_CORPUS.keys)
SEARCH_CONTROLS: Mapping[str, object] = MappingProxyType({"top_k": 20, "lane": "hybrid"})
"""What both surfaces get besides the query and the names.

``top_k`` is above every key's in-scope set, at most acl.admin's fifteen documents, so each
surface returns the whole set whatever the tie order, and no tenant override changes it.
"""
MCP_ONLY_CONTROLS: Mapping[str, object] = MappingProxyType({"score_threshold": 0.0})
"""The threshold ``vector_search`` defaults, set to the no threshold HTTP applies."""
NARROWED_QUERY = "CANARY"
"""The query of every scenario that names a project, a source or a tenant."""
RANDOM_PROJECT = "prj_random"
RANDOM_SOURCE = "src_random"
ACCESS_CODES: Mapping[int, str] = MappingProxyType(
    {403: "forbidden", 503: "dependency_unavailable"}
)
"""The error code of an access refusal, for each status other refusals share."""
type ClientOpener = Callable[
    [str | None], AbstractAsyncContextManager[Client[StreamableHttpTransport]]
]
type Initializer = Callable[[str | None], Awaitable[httpx.Response]]


class WorldKind(StrEnum):
    """The world a parity test runs on."""

    EMBEDDED = "embedded"
    LIVE = "live"
    STACK = "stack"


class ScenarioKind(StrEnum):
    """What one parity scenario asks both surfaces."""

    WHOAMI = "whoami"
    SEARCH = "search"
    NARROW = "narrow"
    TENANT = "tenant"


class ArgumentsOutcome(StrEnum):
    """The answer to a request whose arguments break the schema or the tenant rule."""

    INVALID = "invalid"


type Outcome = AccessOutcome | ArgumentsOutcome


@dataclass(frozen=True)
class ParityScenario:
    """One request sent to both surfaces by every corpus key.

    Attributes:
        kind: What the request asks.
        token: The canary token a search queries.
        project_key: The corpus project, or ``RANDOM_PROJECT``, a search names.
        source_key: The corpus source, or ``RANDOM_SOURCE``, a search names.
        tenant_id: The tenant a search names.
    """

    kind: ScenarioKind
    token: str | None = None
    project_key: str | None = None
    source_key: str | None = None
    tenant_id: str | None = None

    @property
    def label(self) -> str:
        """The scenario as a failure message names it, without any key."""
        named = self.token or self.project_key or self.source_key or self.tenant_id
        return self.kind.value if named is None else f"{self.kind.value}:{named}"


def parity_scenarios(corpus: CanaryCorpus = CANARY_CORPUS) -> tuple[ParityScenario, ...]:
    """Return every scenario of the corpus: who am I, each token, each name and each tenant.

    Args:
        corpus: Sources, projects and tenants to name.

    Returns:
        The scenarios, in a stable order.
    """
    return (
        ParityScenario(ScenarioKind.WHOAMI),
        *(
            ParityScenario(ScenarioKind.SEARCH, token=token)
            for token in sorted(source.canary for source in corpus.sources)
        ),
        *(
            ParityScenario(ScenarioKind.NARROW, project_key=key)
            for key in (*(project.key for project in corpus.projects), RANDOM_PROJECT)
        ),
        *(
            ParityScenario(ScenarioKind.NARROW, source_key=key)
            for key in (*(source.key for source in corpus.sources), RANDOM_SOURCE)
        ),
        *(
            ParityScenario(ScenarioKind.TENANT, tenant_id=tenant.tenant_id)
            for tenant in corpus.tenants
        ),
    )


PARITY_SCENARIOS = parity_scenarios()
"""Every scenario of ``CANARY_CORPUS``, generated, never written by hand."""


@dataclass(frozen=True)
class HttpRequest:
    """One HTTP request, without its ``Authorization`` header.

    Attributes:
        method: The HTTP method.
        path: The path, from the API root.
        body: The JSON body, or ``None`` for none.
        headers: Further headers, such as ``X-Tenant-Id``.
        params: Query parameters.
    """

    method: str
    path: str
    body: Mapping[str, object] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    params: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCall:
    """One MCP tool call.

    Attributes:
        tool: The tool's name.
        arguments: The tool's arguments.
    """

    tool: str
    arguments: Mapping[str, object]


@dataclass(frozen=True)
class McpAnswer:
    """Everything an MCP client receives from one tool call.

    Attributes:
        texts: The text of each content block, in order.
        is_error: Whether the server marked the call as failed.
        structured: The structured result, or ``None`` when the call failed.
    """

    texts: tuple[str, ...]
    is_error: bool
    structured: dict[str, object] | None

    @classmethod
    def of(cls, result: CallToolResult) -> McpAnswer:
        """Return everything ``result`` holds, checking every block is text."""
        texts = tuple(block.text for block in result.content if isinstance(block, TextContent))
        assert len(texts) == len(result.content)
        structured = result.structured_content
        assert structured is None or isinstance(structured, dict)
        return cls(texts, result.is_error, structured)

    def serialized(self) -> str:
        """Return the whole answer as JSON, for searching it for names and tokens."""
        return json.dumps(
            {"texts": self.texts, "is_error": self.is_error, "structured": self.structured},
            sort_keys=True,
            default=str,
        )


def http_outcome(response: httpx.Response) -> Outcome:
    """Return how an HTTP request ended, as an access outcome or invalid arguments.

    Args:
        response: The answer to one request.

    Returns:
        ``ALLOWED`` for 200, the refusal of 401, 403, 404, 503 and a ``tenant_required``
        400, and ``INVALID`` for any other 400 or 422. A 403 or 503 that no access check
        made fails the check: its error code is not the one in ``ACCESS_CODES``, or the 503
        names another dependency than the permission store.
    """
    statuses: Mapping[int, Outcome] = {
        200: AccessOutcome.ALLOWED,
        401: AccessOutcome.UNAUTHENTICATED,
        403: AccessOutcome.FORBIDDEN,
        404: AccessOutcome.NOT_FOUND,
        422: ArgumentsOutcome.INVALID,
        503: AccessOutcome.UNAVAILABLE,
    }
    if response.status_code == 400:
        code = response.json()["error"]["code"]
        return (
            AccessOutcome(code)
            if code == AccessOutcome.TENANT_REQUIRED
            else ArgumentsOutcome.INVALID
        )
    assert response.status_code in statuses, response.status_code
    if response.status_code in ACCESS_CODES:
        error = response.json()["error"]
        refusal = f"{error['code']}: {error['message']}"
        assert error["code"] == ACCESS_CODES[response.status_code], refusal
        assert response.status_code != 503 or error["message"] == UNAVAILABLE_MESSAGE, refusal
    return statuses[response.status_code]


def mcp_outcome(answer: McpAnswer) -> Outcome:
    """Return how an MCP call ended, as an access outcome or invalid arguments.

    An access refusal leads its one text block with its outcome. Any other caller error,
    such as a schema refusal or a malformed tenant, is invalid arguments. A masked error
    of the tool's own fails the check.

    Args:
        answer: Everything the client received.

    Returns:
        ``ALLOWED`` for a success, the refusal its text leads with, else ``INVALID``.
    """
    if not answer.is_error:
        return AccessOutcome.ALLOWED
    (text,) = answer.texts
    assert not text.startswith("Error calling tool"), text
    outcome, separator, _ = text.partition(": ")
    if separator and outcome in {value.value for value in AccessOutcome}:
        return AccessOutcome(outcome)
    return ArgumentsOutcome.INVALID


def bearer(raw_key: str) -> str:
    """Return the ``Authorization`` value that presents ``raw_key``."""
    return f"Bearer {raw_key}"


class CorpusIds(Protocol):
    """The ID each corpus project and source has in one world."""

    @property
    def project_ids(self) -> Mapping[str, str]:
        """The ID of each corpus project, by project key."""
        ...

    @property
    def source_ids(self) -> Mapping[str, str]:
        """The ID of each corpus source, by source key."""
        ...


def parity_calls(scenario: ParityScenario, ids: CorpusIds) -> tuple[HttpRequest, ToolCall]:
    """Return the HTTP request and the MCP call of one scenario in one world.

    A random name is sent as it is. HTTP names the tenant in ``X-Tenant-Id``, MCP in the
    ``tenant_id`` argument, and only MCP gets ``MCP_ONLY_CONTROLS``.

    Args:
        scenario: The scenario.
        ids: The world's project and source IDs.

    Returns:
        The request and the call.
    """
    body: dict[str, object] = {"query": NARROWED_QUERY, **SEARCH_CONTROLS}
    headers: dict[str, str] = {}
    match scenario.kind:
        case ScenarioKind.WHOAMI:
            return HttpRequest("GET", ME_PATH), ToolCall(WHOAMI_TOOL, {})
        case ScenarioKind.SEARCH:
            body["query"] = scenario.token
        case ScenarioKind.NARROW:
            body.update(_narrowing(scenario, ids))
        case ScenarioKind.TENANT:
            assert scenario.tenant_id is not None
            headers[TENANT_HEADER] = scenario.tenant_id
        case _:
            assert_never(scenario.kind)
    tenant = {} if scenario.tenant_id is None else {"tenant_id": scenario.tenant_id}
    return (
        HttpRequest("POST", SEARCH_PATH, body, headers),
        ToolCall(SEARCH_TOOL, {**body, **tenant, **MCP_ONLY_CONTROLS}),
    )


def _narrowing(scenario: ParityScenario, ids: CorpusIds) -> dict[str, list[str]]:
    """Return the ``project_ids`` or ``source_ids`` a narrowing scenario names."""
    if scenario.project_key is not None:
        return {"project_ids": [ids.project_ids.get(scenario.project_key, scenario.project_key)]}
    assert scenario.source_key is not None
    return {"source_ids": [ids.source_ids.get(scenario.source_key, scenario.source_key)]}


class McpSession:
    """One MCP client session, as one key opened it.

    Args:
        client: The connected client.
        pace: Waits before each call, as the world's rate limits need.
    """

    def __init__(
        self, client: Client[StreamableHttpTransport], pace: Callable[[], Awaitable[None]]
    ) -> None:
        self._client = client
        self._pace = pace

    async def call(self, call: ToolCall) -> McpAnswer:
        """Make one tool call and return everything the client received, a failure included."""
        await self._pace()
        result = await self._client.call_tool(call.tool, dict(call.arguments), raise_on_error=False)
        return McpAnswer.of(result)

    async def tool_names(self) -> list[str]:
        """Return the name of every tool the session lists."""
        await self._pace()
        return [tool.name for tool in await self._client.list_tools()]


@dataclass(frozen=True)
class McpEndpoint:
    """How a world's MCP transport is reached.

    Attributes:
        open_client: Opens a client session that sends the given ``Authorization`` value,
            or none for ``None``.
        initialize: Sends one raw ``initialize`` request with that value.
    """

    open_client: ClientOpener
    initialize: Initializer


class Served:
    """Both transports of one world, started for the test's block.

    Args:
        http: A client of the world's HTTP API.
        mcp: The world's MCP transport.
        mcp_pacing: Seconds to wait before each MCP request, for a rate-limited stack. A
            stack's ``http`` client paces itself.
    """

    def __init__(
        self, http: httpx.AsyncClient, mcp: McpEndpoint, *, mcp_pacing: float = 0.0
    ) -> None:
        self._http = http
        self._mcp = mcp
        self._mcp_pacing = mcp_pacing

    async def http(self, authorization: str | None, request: HttpRequest) -> httpx.Response:
        """Send one HTTP request with the given ``Authorization`` value, or none."""
        headers = dict(request.headers)
        if authorization is not None:
            headers["Authorization"] = authorization
        return await self._http.request(
            request.method,
            request.path,
            json=None if request.body is None else dict(request.body),
            headers=headers,
            params=dict(request.params),
        )

    @asynccontextmanager
    async def session(self, authorization: str | None) -> AsyncIterator[McpSession]:
        """Open one MCP session with the given ``Authorization`` value, or none."""
        await self._pace_mcp()
        async with self._mcp.open_client(authorization) as client:
            yield McpSession(client, self._pace_mcp)

    async def initialize(self, authorization: str | None) -> httpx.Response:
        """Send one raw MCP ``initialize`` request with the given ``Authorization`` value."""
        await self._pace_mcp()
        return await self._mcp.initialize(authorization)

    async def _pace_mcp(self) -> None:
        """Wait the pacing before an MCP request, which is zero in process."""
        if self._mcp_pacing:
            await asyncio.sleep(self._mcp_pacing)


class Surfaces(Protocol):
    """Both transports of one world, ready to serve, and the world's cache controls."""

    @property
    def kind(self) -> WorldKind:
        """Which world it is."""
        ...

    @property
    def keys(self) -> Mapping[str, str]:
        """The raw key of each corpus key, by key name."""
        ...

    @property
    def admin_key(self) -> str:
        """The raw key of CANARY-TENANT-A's tenant admin."""
        ...

    @property
    def project_ids(self) -> Mapping[str, str]:
        """The ID of each corpus project, by project key."""
        ...

    @property
    def source_ids(self) -> Mapping[str, str]:
        """The ID of each corpus source, by source key."""
        ...

    def serve(self) -> AbstractAsyncContextManager[Served]:
        """Start both transports for the block."""
        ...

    async def past_ttl(self, settled: Callable[[], Awaitable[bool]], *, what: str) -> None:
        """Let every cached context expire, then require that ``settled`` holds.

        Args:
            settled: Tells whether both surfaces show a change of access.
            what: The change, named in the failure beside the times it was given.

        Raises:
            AssertionError: The change does not show although every context has expired.
        """
        ...

    async def point_count(self, tenant_id: str) -> int | None:
        """Return how many points the tenant's evidence collection holds.

        ``None`` on a stack, whose stores this suite does not read.
        """
        ...


ADMIN_GROUPS = "/v1/admin/groups"
ADMIN_GRANTS = "/v1/admin/grants"
ADMIN_KEYS = "/v1/admin/keys"
ADMIN_PAGE = {"limit": "100"}
TEST_KEY_DAYS = 1
"""Lifetime of every key a test issues through the admin API, in days."""
RESET_ADVICE = "reset the test tenants with `harborrag acl canary-reset --yes`"
"""How to bring back a corpus group or grant that a stack has lost."""


@dataclass(frozen=True)
class IssuedServiceKey:
    """A service key the admin issued, as shown once.

    Attributes:
        key_id: The key's public ID.
        secret: The whole raw key; never printed.
    """

    key_id: str
    secret: str = field(repr=False)


class TenantAdmin:
    """CANARY-TENANT-A's tenant admin, acting through the HTTP admin API of one served world.

    Every call checks its status, so a refused admin step fails the test where it happens.

    Args:
        served: The started transports.
        raw_key: The admin's raw key.
    """

    def __init__(self, served: Served, raw_key: str) -> None:
        self._served = served
        self._authorization = bearer(raw_key)

    async def group_id(self, name: str) -> str:
        """Return the ID of the tenant's group called ``name``, failing without one."""
        groups = await self._listed(ADMIN_GROUPS, {})
        found = [str(group["group_id"]) for group in groups if group["name"] == name]
        assert found, f"CANARY-TENANT-A has no group {name}; {RESET_ADVICE}"
        return found[0]

    async def grants(self, group_id: str) -> list[Mapping[str, object]]:
        """Return every grant the group holds."""
        return await self._listed(ADMIN_GRANTS, {"group_id": group_id})

    async def create_group(self, name: str) -> str:
        """Create a group and return its ID."""
        created = await self._sent(HttpRequest("POST", ADMIN_GROUPS, {"name": name}), 201)
        return str(created["group_id"])

    async def group_id_or_new(self, name: str) -> str:
        """Return the ID of the group called ``name``, creating it when it is missing."""
        request = HttpRequest("POST", ADMIN_GROUPS, {"name": name})
        response = await self._served.http(self._authorization, request)
        if response.status_code == 409:
            return await self.group_id(name)
        assert response.status_code == 201, response.text
        return str(response.json()["group_id"])

    async def grant(self, group_id: str, target: Mapping[str, str]) -> str:
        """Give the group the reader role on ``target`` and return the grant's ID.

        Args:
            group_id: The group.
            target: ``project_id`` and ``source_id`` of the target; empty for the tenant.

        Returns:
            The new grant's ID.
        """
        body = {"group_id": group_id, "role": GrantRole.READER.value, **target}
        created = await self._sent(HttpRequest("POST", ADMIN_GRANTS, body), 201)
        return str(created["grant_id"])

    async def issue_service_key(self, group_id: str, name: str) -> IssuedServiceKey:
        """Issue the group a service key of one day and return it."""
        body = {"group_id": group_id, "name": name, "expires_in_days": TEST_KEY_DAYS}
        issued = await self._sent(HttpRequest("POST", ADMIN_KEYS, body), 201)
        return IssuedServiceKey(str(issued["key_id"]), str(issued["secret"]))

    async def live_keys(self, group_id: str) -> list[Mapping[str, object]]:
        """Return every key of the group that is not revoked, without its secret."""
        keys = await self._listed(ADMIN_KEYS, {})
        return [key for key in keys if key["owner_id"] == group_id and key["revoked_at"] is None]

    async def revoke_key(self, key_id: str) -> None:
        """Revoke a key."""
        await self._sent(HttpRequest("DELETE", f"{ADMIN_KEYS}/{key_id}"), 204)

    async def revoke_grant(self, grant_id: str) -> None:
        """Revoke a grant."""
        await self._sent(HttpRequest("DELETE", f"{ADMIN_GRANTS}/{grant_id}"), 204)

    async def _sent(self, request: HttpRequest, status: int) -> Mapping[str, object]:
        """Send ``request``, check its status and return its JSON body, empty for none."""
        response = await self._served.http(self._authorization, request)
        assert response.status_code == status, (request.method, request.path, response.text)
        return response.json() if response.content else {}

    async def _listed(self, path: str, params: Mapping[str, str]) -> list[Mapping[str, object]]:
        """Return every item of a listing, page by page."""
        items: list[Mapping[str, object]] = []
        query = {**ADMIN_PAGE, **params}
        while True:
            page = await self._sent(HttpRequest("GET", path, params=query), 200)
            listed = page["items"]
            assert isinstance(listed, list)
            items.extend(listed)
            cursor = page["next_cursor"]
            if not isinstance(cursor, str):
                return items
            query = {**query, "cursor": cursor}


def employees_target(ids: CorpusIds) -> Mapping[str, str]:
    """Return the EMPLOYEES source as a grant target: its project's ID and its own."""
    return {"project_id": ids.project_ids[PROJECT_A], "source_id": ids.source_ids["employees"]}


async def _hr_employees_grants(admin: TenantAdmin, ids: CorpusIds) -> list[str]:
    """Return the ID of each grant the HR group holds on the EMPLOYEES source."""
    source_id = ids.source_ids["employees"]
    grants = await admin.grants(await admin.group_id(HR_GROUP))
    return [str(grant["grant_id"]) for grant in grants if grant["source_id"] == source_id]


async def revoke_hr_employees(admin: TenantAdmin, ids: CorpusIds) -> None:
    """Revoke the HR group's one reader grant on the EMPLOYEES source, failing without it."""
    held = await _hr_employees_grants(admin, ids)
    assert len(held) == 1, (
        f"the {HR_GROUP} group holds {len(held)} grants on the EMPLOYEES source, not one; "
        f"{RESET_ADVICE}"
    )
    await admin.revoke_grant(held[0])


@asynccontextmanager
async def hr_employees_kept(
    admin: TenantAdmin, surfaces: Surfaces, found: Callable[[], Awaitable[bool]]
) -> AsyncIterator[None]:
    """Let the block revoke HR's reader grant on EMPLOYEES, and give it back however it ends.

    A revocation whose answer was lost may still have been applied, so the grant is looked
    up, never assumed. It is given back before the block too, because an interrupted run may
    have left it missing. Each time, both surfaces must find EMPLOYEES again before anything
    else reads the world. When the block fails, its own failure is raised even if the grant
    does not come back; a note on it says so.

    Args:
        admin: The tenant admin.
        surfaces: Both transports of the world.
        found: Tells whether both surfaces find EMPLOYEES for a member of HR.
    """

    async def restore() -> None:
        if not await _hr_employees_grants(admin, surfaces):
            await admin.grant(await admin.group_id(HR_GROUP), employees_target(surfaces))
        await surfaces.past_ttl(found, what="HR reading EMPLOYEES again")

    await restore()
    try:
        yield
    except BaseException as failure:
        try:
            await restore()
        except Exception as lost:  # noqa: BLE001 - the block's own failure is raised, this is its note
            failure.add_note(
                f"HR's grant on EMPLOYEES did not come back either ({type(lost).__name__}: "
                f"{lost}); {RESET_ADVICE}"
            )
        raise
    await restore()


@asynccontextmanager
async def migrated_key(admin: TenantAdmin) -> AsyncIterator[str]:
    """Hold the key a migrated ``"*"`` key became, revoked with its grant when the block exits.

    Moving keys off ``"*"`` gave each one a service group ``mcp-<owner>`` with a reader
    grant on its own tenant only. This key is that shape: a service key of the group
    ``mcp-legacy-all`` that reads CANARY-TENANT-A whole and holds no grant over every tenant.
    A group that a key, even a revoked one, still names cannot be deleted, so every run
    reuses that one group and leaves it with no grant and no live key of its own. What an
    interrupted run left is revoked first, or its key would read the tenant again.

    Args:
        admin: The tenant admin.

    Yields:
        str: The raw key.
    """
    group_id = await admin.group_id_or_new(MIGRATED_GROUP)
    await _clear_migrated_group(admin, group_id)
    try:
        await admin.grant(group_id, {})
        issued = await admin.issue_service_key(group_id, f"{MIGRATED_GROUP}-{secrets.token_hex(4)}")
        yield issued.secret
    finally:
        await _clear_migrated_group(admin, group_id)


async def _clear_migrated_group(admin: TenantAdmin, group_id: str) -> None:
    """Revoke every live key ``migrated_key`` ever issued, then every grant of the group.

    Both are looked up, so one whose creation succeeded but lost its answer goes too.
    """
    for key in await admin.live_keys(group_id):
        if str(key["name"]).startswith(f"{MIGRATED_GROUP}-"):
            await admin.revoke_key(str(key["key_id"]))
    for grant in await admin.grants(group_id):
        await admin.revoke_grant(str(grant["grant_id"]))


async def revoked_key(admin: TenantAdmin, group_name: str) -> str:
    """Issue a service key of an existing group, revoke it, and return the raw key.

    The key is never presented before it is revoked, so no process has it cached.

    Args:
        admin: The tenant admin.
        group_name: The group the key acts for.

    Returns:
        The revoked raw key.
    """
    group_id = await admin.group_id(group_name)
    issued = await admin.issue_service_key(group_id, f"parity-revoked-{secrets.token_hex(4)}")
    await admin.revoke_key(issued.key_id)
    return issued.secret
