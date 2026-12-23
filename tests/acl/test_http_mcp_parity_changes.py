"""HTTP and MCP take the same changes alike: revocations, outages, migrated and bad keys.

Each test changes its world, so each takes a world of its own: it revokes a grant or a
key, breaks the permission store, or adds a group, a grant and a key through the tenant
admin. A test that changes a stack restores it before it ends. Every security test names
the mutant it kills. Every key is synthetic, and a test never prints one.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from functools import partial

import httpx
import pytest

from harborrag_core.contracts.access import AccessOutcome
from harborrag_core.schemas.ids import GroupId
from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_A, TENANT_B

from .parity_support import (
    KEY_NAMES,
    MCP_ONLY_CONTROLS,
    ME_PATH,
    SEARCH_CONTROLS,
    SEARCH_PATH,
    SEARCH_TOOL,
    HttpRequest,
    McpAnswer,
    Outcome,
    Served,
    Surfaces,
    TenantAdmin,
    ToolCall,
    WorldKind,
    bearer,
    hr_employees_kept,
    http_outcome,
    mcp_outcome,
    migrated_key,
    revoke_hr_employees,
    revoked_key,
)
from .parity_worlds import InProcessWorld, store_down

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

HR_USER = "hr.user"
EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
RECRUITING_CANARY = "CANARY-RECRUITING"
HR_CANARIES = frozenset({EMPLOYEES_CANARY, RECRUITING_CANARY})
"""The canaries hr.user finds: EMPLOYEES through HR alone, RECRUITING through HR and Recruitment."""
HR_QUERY = "CANARY"
"""A query that finds every document hr.user may read, EMPLOYEES's and RECRUITING's alike."""
TENANT_B_CANARY = "CANARY-TENANTB"
TENANT_A_CANARIES = frozenset(
    source.canary
    for source in CANARY_CORPUS.sources
    if CANARY_CORPUS.project(source.project_key).tenant_id == TENANT_A
)
KEYS_WITH_GRANTS = tuple(
    expected.key_name for expected in CANARY_CORPUS.expected if expected.must_find
)
"""The corpus keys whose searches find passages, which the final check then looks up."""
WORKFLOW_GROUP = "Workflow-Service"
MALFORMED_AUTHORIZATION = "Bearer not-a-harborrag-key"
"""A bearer that is no key at all."""
ALL_TENANTS_GROUP = "parity-all-tenants"


def _search(query: str, tenant: str | None = None) -> tuple[HttpRequest, ToolCall]:
    """Return one search for ``query`` on both surfaces, naming ``tenant`` when given."""
    body = {"query": query, **SEARCH_CONTROLS}
    headers = {} if tenant is None else {"X-Tenant-Id": tenant}
    named = {} if tenant is None else {"tenant_id": tenant}
    return (
        HttpRequest("POST", SEARCH_PATH, body, headers),
        ToolCall(SEARCH_TOOL, {**body, **named, **MCP_ONLY_CONTROLS}),
    )


async def _both(
    served: Served, authorization: str, searches: tuple[HttpRequest, ToolCall]
) -> tuple[httpx.Response, McpAnswer]:
    """Send one search to both surfaces with ``authorization``, in an MCP session of its own."""
    request, call = searches
    response = await served.http(authorization, request)
    async with served.session(authorization) as session:
        return response, await session.call(call)


def _canaries(response: httpx.Response, answer: McpAnswer) -> tuple[set[str], set[str]]:
    """Return the EMPLOYEES and RECRUITING canaries each answer holds."""
    return (
        {canary for canary in HR_CANARIES if canary in response.text},
        {canary for canary in HR_CANARIES if canary in answer.serialized()},
    )


def _outcomes(response: httpx.Response, answer: McpAnswer) -> tuple[Outcome, Outcome]:
    """Return how each surface's search ended."""
    return http_outcome(response), mcp_outcome(answer)


async def _employees_found(served: Served, authorization: str, *, expected: bool) -> bool:
    """Tell whether both surfaces answer the search and agree with ``expected`` on EMPLOYEES."""
    searched = await _both(served, authorization, _search(HR_QUERY))
    if _outcomes(*searched) != (AccessOutcome.ALLOWED,) * 2:
        return False
    return all((EMPLOYEES_CANARY in found) is expected for found in _canaries(*searched))


def _documents(response: httpx.Response, answer: McpAnswer) -> tuple[set[str], set[str]]:
    """Return the documents of each surface's successful search."""
    assert answer.structured is not None
    passages = answer.structured["results"]
    assert isinstance(passages, list)
    return (
        {str(item["document_id"]) for item in response.json()["items"]},
        {str(passage["metadata"]["document_id"]) for passage in passages},
    )


@pytest.mark.timeout(240)
async def test_revocation_applies_to_both_surfaces_within_60_seconds(surfaces: Surfaces) -> None:
    """Revoking HR's EMPLOYEES grant drops EMPLOYEES from hr.user's search on both surfaces in time.

    Before the revocation both surfaces find the EMPLOYEES and RECRUITING canaries. Once the access
    cache time has passed, both still answer the search with the same documents, both
    find RECRUITING and neither finds EMPLOYEES. The world's points are untouched, because a
    revocation re-embeds nothing. The stack's points are not counted here, since this
    suite reads none of its stores; the HTTP demo's revocation test counts them. The
    grant is given back, and found again on both surfaces, before the test ends. On a stack
    the test may wait out the cache time three times, so its timeout is above the default.

    Kills: a revocation that never reaches the cached context; an MCP surface that keeps
    a caller of its own, so MCP still finds EMPLOYEES after HTTP stops; an MCP surface that
    refuses the search once EMPLOYEES is gone while HTTP answers it; a revocation that strips
    the caller's other grants, so RECRUITING goes too.
    """
    authorization = bearer(surfaces.keys[HR_USER])
    points = await surfaces.point_count(TENANT_A)

    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        employees_found = partial(_employees_found, served, authorization)
        async with hr_employees_kept(admin, surfaces, partial(employees_found, expected=True)):
            before = await _both(served, authorization, _search(HR_QUERY))
            await revoke_hr_employees(admin, surfaces)
            await surfaces.past_ttl(
                partial(employees_found, expected=False), what="HR losing EMPLOYEES"
            )
            after = await _both(served, authorization, _search(HR_QUERY))

    assert _canaries(*before) == (HR_CANARIES, HR_CANARIES)
    assert _outcomes(*after) == (AccessOutcome.ALLOWED,) * 2
    http_documents, mcp_documents = _documents(*after)
    assert http_documents == mcp_documents
    assert _canaries(*after) == ({RECRUITING_CANARY}, {RECRUITING_CANARY})
    if surfaces.kind is WorldKind.STACK:
        assert points is None
    else:
        assert points is not None
        assert points > 0
        assert await surfaces.point_count(TENANT_A) == points


async def test_store_down_reports_unavailable_on_mcp_for_every_key(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """With the permission store down, the key check answers 503 on HTTP and ``unavailable:`` on MCP.

    Every cached context has expired, so each request fails where its key is checked and
    none reaches a search. Neither surface returns a passage: HTTP has no ``items`` and MCP
    no structured result. The next test covers a key checked just before the outage.

    Mutant killed: a key check that takes the outage for an unknown key, which refuses every
    key with 401.
    """
    answers: dict[str, tuple[Outcome, Outcome, bool, object]] = {}

    async with surfaces.serve() as served, store_down(world):
        for key_name in KEY_NAMES:
            response, answer = await _both(
                served, bearer(world.keys[key_name]), _search(EMPLOYEES_CANARY)
            )
            answers[key_name] = (
                http_outcome(response),
                mcp_outcome(answer),
                "items" in response.json(),
                answer.structured,
            )

    assert answers == dict.fromkeys(
        KEY_NAMES, (AccessOutcome.UNAVAILABLE, AccessOutcome.UNAVAILABLE, False, None)
    )


async def test_store_down_after_the_key_check_reports_unavailable_on_both_surfaces(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """A search whose key was checked before the outage is unavailable too, never empty.

    Every key with a grant searches both surfaces first, so each surface has its context
    cached. The store then goes down inside the cache time: the search embeds its query,
    and fails where the passages found are checked against the store. A key without a grant
    finds nothing and reads no store, so it is left out.

    Mutants killed: the outage answered as an empty result by the HTTP route, by the MCP
    tool, or by a final check that takes it for unknown documents; and a final check that
    returns the passages unchecked.
    """
    query = _search(HR_QUERY)
    answers: dict[str, tuple[Outcome, Outcome, bool, object]] = {}
    searched: dict[str, bool] = {}

    async with surfaces.serve() as served:
        for key_name in KEYS_WITH_GRANTS:
            before = await _both(served, bearer(world.keys[key_name]), query)
            assert all(_documents(*before)), key_name
        async with world.store_down():
            for key_name in KEYS_WITH_GRANTS:
                authorization = bearer(world.keys[key_name])
                reads = [world.retrieval_reads()]
                response = await served.http(authorization, query[0])
                reads.append(world.retrieval_reads())
                async with served.session(authorization) as session:
                    answer = await session.call(query[1])
                reads.append(world.retrieval_reads())
                searched[key_name] = reads[0] < reads[1] < reads[2]
                answers[key_name] = (
                    http_outcome(response),
                    mcp_outcome(answer),
                    "items" in response.json(),
                    answer.structured,
                )

    assert searched == dict.fromkeys(KEYS_WITH_GRANTS, True)
    assert answers == dict.fromkeys(
        KEYS_WITH_GRANTS, (AccessOutcome.UNAVAILABLE, AccessOutcome.UNAVAILABLE, False, None)
    )


async def test_migrated_all_tenants_key_cannot_reach_another_tenant(surfaces: Surfaces) -> None:
    """The key a ``"*"`` key became reads its own tenant whole and never another one.

    The key is a service key whose group holds a reader grant on CANARY-TENANT-A only, the
    shape moving keys off ``"*"`` gave them, and no grant over every tenant. Naming
    CANARY-TENANT-B is not found on both surfaces, and neither body names a TENANT-B
    canary. Naming no tenant finds every CANARY-TENANT-A canary on both.

    Kills: the legacy ``"*"`` or tenant-shared path that let such a key read every tenant.
    """
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        async with migrated_key(admin) as raw_key:
            foreign = await _both(served, bearer(raw_key), _search("CANARY", TENANT_B))
            own = await _both(served, bearer(raw_key), _search("CANARY"))

    assert (http_outcome(foreign[0]), mcp_outcome(foreign[1])) == (AccessOutcome.NOT_FOUND,) * 2
    assert TENANT_B_CANARY not in foreign[0].text
    assert TENANT_B_CANARY not in foreign[1].serialized()
    assert (http_outcome(own[0]), mcp_outcome(own[1])) == (AccessOutcome.ALLOWED,) * 2
    for found in (own[0].text, own[1].serialized()):
        assert {canary for canary in TENANT_A_CANARIES if canary in found} == TENANT_A_CANARIES
        assert TENANT_B_CANARY not in found


async def _refusals(
    served: Served, authorizations: Mapping[str, str | None]
) -> dict[str, tuple[tuple[int, object], tuple[int, object, str | None]]]:
    """Return each bearer's HTTP and raw MCP ``initialize`` answer, without trace IDs."""
    refused = {}
    for name, authorization in authorizations.items():
        response = await served.http(authorization, HttpRequest("GET", "/v1/me"))
        error = dict(response.json()["error"])
        error.pop("trace_id", None)
        initialized = await served.initialize(authorization)
        refused[name] = (
            (response.status_code, error),
            (
                initialized.status_code,
                initialized.json(),
                initialized.headers.get("www-authenticate"),
            ),
        )
    return refused


def _alike(refused: Mapping[str, tuple[object, object]]) -> bool:
    """Tell whether every bearer got the one HTTP answer and the one MCP answer."""
    return len({repr(answers) for answers in refused.values()}) == 1


async def test_bad_keys_are_refused_identically(surfaces: Surfaces) -> None:
    """A missing, a malformed and a revoked key get one 401 on each surface.

    HTTP answers one error envelope and the MCP endpoint one challenge and body, so a
    caller cannot tell the three apart; across the surfaces only the status is shared.
    The revoked key was never presented before it was revoked, so no cache holds it.

    Kills: a revoked key that a surface still accepts, and a refusal that tells a revoked
    key from one that never existed.
    """
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        revoked = await revoked_key(admin, WORKFLOW_GROUP)
        refused = await _refusals(
            served,
            {"missing": None, "malformed": MALFORMED_AUTHORIZATION, "revoked": bearer(revoked)},
        )

    assert {name: (http[0], mcp[0]) for name, (http, mcp) in refused.items()} == dict.fromkeys(
        refused, (401, 401)
    )
    assert _alike(refused)


async def _key_statuses(served: Served, authorization: str) -> tuple[int, int]:
    """Return the status of who am I on HTTP and of a raw MCP ``initialize``."""
    response = await served.http(authorization, HttpRequest("GET", ME_PATH))
    return response.status_code, (await served.initialize(authorization)).status_code


async def test_key_revoked_while_cached_stops_on_both_surfaces_within_the_cache_time(
    surfaces: Surfaces,
) -> None:
    """A key both surfaces have cached gets 401 on each once the cache time has passed.

    The API revokes the key, so it drops the key from its own cache and refuses it at once.
    The MCP server is another process: it goes on accepting the key it cached until that
    context expires, so the two may disagree for up to 60 seconds. On a stack that window
    runs in real time and may end at any moment, so only its end is checked there.

    Mutants killed: a revocation that leaves the key in the API's own cache, and a cached
    context that never expires.
    """
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        group_id = await admin.group_id(WORKFLOW_GROUP)
        issued = await admin.issue_service_key(group_id, f"parity-cached-{secrets.token_hex(4)}")
        authorization = bearer(issued.secret)
        try:
            cached = await _key_statuses(served, authorization)
        finally:
            await admin.revoke_key(issued.key_id)
        revoked = await _key_statuses(served, authorization)

        async def refused() -> bool:
            """Tell whether both surfaces refuse the key."""
            return await _key_statuses(served, authorization) == (401, 401)

        await surfaces.past_ttl(refused, what="both surfaces refusing the revoked key")

    assert cached == (200, 200)
    if surfaces.kind is not WorldKind.STACK:
        assert revoked == (401, 200)


async def test_expired_key_is_refused_like_a_missing_one(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """An expired key gets the 401 a missing key gets, on each surface.

    Kills: a key check that skips the expiry on either surface, and a refusal that tells
    an expired key from a missing one.
    """
    expired = await world.expired_key()

    async with surfaces.serve() as served:
        refused = await _refusals(served, {"missing": None, "expired": bearer(expired)})

    assert refused["expired"][0][0] == refused["expired"][1][0] == 401
    assert _alike(refused)


async def test_all_tenants_key_must_name_a_tenant_on_both_surfaces(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """A key over every tenant that names none is told a tenant is required, on both surfaces.

    Naming CANARY-TENANT-A or CANARY-TENANT-B then finds the same documents on both, with
    the named tenant's canaries and none of the other's.

    Kills: a surface that picks a tenant for a caller over every tenant, such as its own,
    which searches that tenant whole while the other surface refuses; and one that answers
    a named tenant from the key's own tenant, or from every tenant at once.
    """
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        group_id = await admin.create_group(f"{ALL_TENANTS_GROUP}-{secrets.token_hex(4)}")
        issued = await admin.issue_service_key(group_id, f"{ALL_TENANTS_GROUP}-key")
        await world.grant_every_tenant(GroupId(group_id))
        unnamed = await _both(served, bearer(issued.secret), _search("CANARY"))
        named = {
            tenant: await _both(served, bearer(issued.secret), _search("CANARY", tenant))
            for tenant in (TENANT_A, TENANT_B)
        }

    assert (http_outcome(unnamed[0]), mcp_outcome(unnamed[1])) == (
        AccessOutcome.TENANT_REQUIRED,
    ) * 2
    canaries = {TENANT_A: TENANT_A_CANARIES, TENANT_B: frozenset({TENANT_B_CANARY})}
    for tenant, answers in named.items():
        assert _outcomes(*answers) == (AccessOutcome.ALLOWED,) * 2, tenant
        http_documents, mcp_documents = _documents(*answers)
        assert http_documents == mcp_documents, tenant
        for whole in (answers[0].text, answers[1].serialized()):
            found = {canary for canary in frozenset().union(*canaries.values()) if canary in whole}
            assert found == canaries[tenant], tenant
