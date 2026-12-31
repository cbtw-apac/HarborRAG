"""The access-control demo, one test per step, over HTTP only.

Each test follows one step an operator shows: the bootstrap admin key, people, groups,
grants and keys made through the admin API, who each key is, what each key finds, the 404
for what a key may not see, the 403 for a reader on an admin route, and what a revoked
grant and a revoked key stop within the cache TTL. A test that changes access puts it back
before it ends. The demo user stays because no route deletes users. Group and key names
carry a run token, so a second run never collides with the first. Each
security test names the mutant it kills.
"""

from __future__ import annotations

import secrets
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import timedelta

import httpx
import pytest
from app_test_access import envelope
from e2e_admin import ADMIN, created, issue_temporary_key, remove, track_creation
from e2e_target import (
    KEY_NAMES,
    MUST_FIND,
    E2eTarget,
    canary_tokens,
    list_items,
    wait_for,
)

from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    CanaryGrant,
)
from harborrag_core.security.grants import CallerKind

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.acl,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.xdist_group("acl_postgres"),
]

RUN_TOKEN = secrets.token_hex(4)
"""Suffix of every group and key name this run creates."""
DEMO_EMAIL = "demo.hr@example.com"
"""The one demo user every run reuses, since no route deletes a user."""
SLACK = timedelta(seconds=5)
"""How long past the cache TTL a revocation may take to show."""
CANARY_TOKENS = tuple(sorted(source.canary for source in CANARY_CORPUS.sources))
ROLE_RANK = ("reader", "ingestor", "admin")


def _admin(target: E2eTarget, tenant_id: str = TENANT_A) -> httpx.AsyncClient:
    """Return the client of a tenant's acting admin, the key the bootstrap handed out."""
    return target.client(tenant_id)


async def _found(client: httpx.AsyncClient, query: str) -> frozenset[str]:
    """Search as ``client`` and return the canary tokens of every hit."""
    response = await client.post("/v1/search", json={"query": query, "top_k": 50})
    assert response.status_code == httpx.codes.OK, response.status_code
    return canary_tokens(" ".join(hit["text"] for hit in response.json()["items"]))


async def test_demo_bootstrap_admin_key_works(target: E2eTarget) -> None:
    """CANARY-TENANT-A's bootstrap admin key is a tenant admin that may list the users.

    Mutant killed: who-am-I that drops the caller's role, so the admin key looks like a
    key with no grant.
    """
    admin = _admin(target)

    me = await admin.get("/v1/me")
    users = await admin.get(f"{ADMIN}/users")

    assert me.status_code == httpx.codes.OK
    assert (me.json()["tenant_id"], me.json()["role"]) == (TENANT_A, "admin")
    assert users.status_code == httpx.codes.OK


async def test_demo_admin_api_creates_people_groups_grants_keys(target: E2eTarget) -> None:
    """The admin API makes a person, a group, a membership, a grant and a key, each a 201.

    The new key at once finds the EMPLOYEES canary its grant reaches, and nothing else. The
    person is one fixed demo user, made by the first run and found by every later one,
    because no route deletes users; so repeated runs add no user. The group and key names
    carry the run token, and the teardown revokes the key and the grant, removes the
    member and deletes the group.

    Mutant killed: a grant answered 201 but never written, so the new key finds nothing.
    """
    admin = _admin(target)
    async with AsyncExitStack() as undo:
        user = await _demo_user(admin)
        group_name = f"Demo-HR-{RUN_TOKEN}"
        await track_creation(undo, admin, "groups", "group_id", name=group_name)
        group = created(await admin.post(f"{ADMIN}/groups", json={"name": group_name}), "group_id")
        members = f"groups/{group['group_id']}/members"
        await track_creation(undo, admin, members, "user_id", user_id=user["user_id"])
        added = await admin.post(f"{ADMIN}/{members}", json={"user_id": user["user_id"]})
        assert added.status_code == httpx.codes.CREATED

        grant = {
            "group_id": group["group_id"],
            "project_id": target.project_ids[PROJECT_A],
            "source_id": target.source_ids["employees"],
            "role": "reader",
        }
        await track_creation(undo, admin, "grants", "grant_id", **grant)
        created(await admin.post(f"{ADMIN}/grants", json=grant), "grant_id")
        key = await issue_temporary_key(undo, admin, user["user_id"], f"demo-hr-{RUN_TOKEN}")

        found = await _found(
            target.client(None, raw_authorization=f"Bearer {key['secret']}"), "CANARY-EMPLOYEES"
        )

        assert found == {"CANARY-EMPLOYEES"}


async def _demo_user(admin: httpx.AsyncClient) -> dict[str, str]:
    """Return the fixed demo user, making it with 201 and its ID shape when it is new."""
    known = [user for user in await list_items(admin, "users") if user["email"] == DEMO_EMAIL]
    if known:
        return known[0]
    return created(
        await admin.post(f"{ADMIN}/users", json={"email": DEMO_EMAIL, "display_name": "Demo HR"}),
        "user_id",
    )


def _grant_target(target: E2eTarget, grant: CanaryGrant) -> tuple[str, str | None, str | None]:
    """Return the tenant, project ID and source ID a corpus grant names, as the stack holds them."""
    project_key = grant.project_key
    if grant.source_key is not None:
        project_key = CANARY_CORPUS.source(grant.source_key).project_key
    return (
        grant.tenant_id,
        None if project_key is None else target.project_ids[project_key],
        None if grant.source_key is None else target.source_ids[grant.source_key],
    )


@pytest.mark.parametrize("key_name", KEY_NAMES)
async def test_demo_who_am_i_for_every_key(target: E2eTarget, key_name: str) -> None:
    """``GET /v1/me`` names each key's own tenant, groups and grants, as the corpus defines.

    Group names are resolved by the admin of the key's tenant, since an admin lists only
    its own tenant.

    Mutants killed: who-am-I that lists no grants; who-am-I that drops the role.
    """
    corpus_key = CANARY_CORPUS.key(key_name)
    me = (await target.client(key_name).get("/v1/me")).json()
    names = {
        group["group_id"]: group["name"]
        for group in await list_items(_admin(target, corpus_key.tenant_id), "groups")
    }
    grants = [grant for grant in CANARY_CORPUS.grants if grant.group_name in corpus_key.group_names]

    assert me["tenant_id"] == corpus_key.tenant_id
    assert sorted(names[group_id] for group_id in me["group_ids"]) == sorted(corpus_key.group_names)
    assert Counter(
        (grant["tenant_id"], grant["project_id"], grant["source_id"]) for grant in me["grants"]
    ) == Counter(_grant_target(target, grant) for grant in grants)
    roles = [grant.role.value for grant in grants]
    assert me["role"] == max(roles, key=ROLE_RANK.index, default=None)
    assert (me["user_id"] is None) == (corpus_key.kind is CallerKind.SERVICE)


@pytest.mark.parametrize("token", CANARY_TOKENS)
async def test_demo_hr_and_eng_get_different_results(target: E2eTarget, token: str) -> None:
    """hr.user and eng.user each find a canary only when their grants reach its source.

    Every hit of either key is a canary of its own, so each finds a token exactly when it
    is in that key's must-find set.

    Mutants killed: the caller's readable scope widened to the whole tenant, which the
    vector filter and the final check both read, so both keys get every TENANT_A canary; the
    same with the final check also keeping every candidate.
    """
    for key_name in ("hr.user", "eng.user"):
        found = await _found(target.client(key_name), token)

        assert (token in found) == (token in MUST_FIND[key_name]), key_name
        assert found <= MUST_FIND[key_name], key_name


async def _not_found_pair(target: E2eTarget, item: str) -> tuple[httpx.Response, httpx.Response]:
    """Return hr.user's answers for an item outside its grants and for a random ID."""
    client = target.client("hr.user")
    random_id = f"rnd-{secrets.token_hex(8)}"
    match item:
        case "internal_project" | "tenantb_project":
            project = PROJECT_INTERNAL if item == "internal_project" else PROJECT_B
            path = "/v1/projects/{}/connections"
            named = target.project_ids[project]
        case _:
            path = "/v1/evidence/{}"
            named = target.references.evidence_ids["tenantb"]
    return await client.get(path.format(named)), await client.get(path.format(random_id))


@pytest.mark.parametrize("item", ["internal_project", "tenantb_project", "tenantb_evidence"])
async def test_demo_ungranted_project_and_other_tenant_are_404(
    target: E2eTarget, item: str
) -> None:
    """A project hr.user has no grant on, and TENANT-B's items, answer as a random ID does.

    The TENANT-B evidence ID comes from tenantb.user's own search.

    Mutant killed: a 404 that tells an existing item outside the grants from an unknown
    one, such as "forbidden" or an echoed name.
    """
    named, random = await _not_found_pair(target, item)

    assert (named.status_code, random.status_code) == (404, 404)
    assert envelope(named) == envelope(random)
    assert "CANARY-" not in named.text


async def test_demo_reader_key_on_admin_route_is_403(target: E2eTarget) -> None:
    """eng.user asking for a tenant-wide grant gets 403, and the audit log is unchanged.

    The grant names a target eng.user's grants reach, the tenant, so the use case's actor
    check decides, not the 404 of an unreached target.

    Mutant killed: the actor check skipped on a use-case route, which writes the grant.
    """
    recruitment = target.references.group_ids["Recruitment"]
    before = await target.audit_count()

    async with AsyncExitStack() as undo:
        await track_creation(
            undo,
            _admin(target),
            "grants",
            "grant_id",
            group_id=recruitment,
            project_id=None,
            source_id=None,
            role="reader",
        )
        response = await target.client("eng.user").post(
            f"{ADMIN}/grants", json={"group_id": recruitment, "role": "reader"}
        )
        assert response.status_code == httpx.codes.FORBIDDEN
        assert envelope(response)["code"] == "forbidden"
        assert await target.audit_count() == before


async def _hr_employees_grant_id(target: E2eTarget) -> str | None:
    """Return the ID of HR's reader grant on EMPLOYEES, or ``None`` after its removal."""
    grants = await list_items(_admin(target), "grants", group_id=target.references.group_ids["HR"])
    employees = target.source_ids["employees"]
    return next(
        (
            grant["grant_id"]
            for grant in grants
            if grant["source_id"] == employees and grant["role"] == "reader"
        ),
        None,
    )


def _finds_employees(target: E2eTarget, *, expected: bool) -> Callable[[], Awaitable[bool]]:
    """Return a check that hr.user's search for CANARY-EMPLOYEES finds it, or does not."""

    async def check() -> bool:
        """Tell whether hr.user's search finds CANARY-EMPLOYEES exactly when ``expected``."""
        return (
            "CANARY-EMPLOYEES" in await _found(target.client("hr.user"), "CANARY-EMPLOYEES")
        ) is expected

    return check


async def _wait_past_cache(
    target: E2eTarget, condition: Callable[[], Awaitable[bool]], *, what: str
) -> None:
    """Give a change of access the longest cache time and ``SLACK`` to show, naming both."""
    await wait_for(
        condition,
        within=target.cache_ttl + SLACK,
        what=f"{what}, with a key cached for up to {target.cache_ttl},",
    )


async def _regrant_hr_employees(target: E2eTarget) -> None:
    """Grant HR reader on the EMPLOYEES source again and wait until hr.user finds EMPLOYEES again."""
    if await _hr_employees_grant_id(target) is None:
        regranted = await _admin(target).post(
            f"{ADMIN}/grants",
            json={
                "group_id": target.references.group_ids["HR"],
                "project_id": target.project_ids[PROJECT_A],
                "source_id": target.source_ids["employees"],
                "role": "reader",
            },
        )
        assert regranted.status_code == httpx.codes.CREATED
    await _wait_past_cache(
        target,
        _finds_employees(target, expected=True),
        what="hr.user finding CANARY-EMPLOYEES again",
    )


# Both removal and restoration can take the full 60-second TTL plus polling slack.
@pytest.mark.timeout(180)
async def test_demo_revoke_hr_employees_grant_drops_employees_within_ttl_no_reembed_one_audit_row(
    target: E2eTarget,
) -> None:
    """Revoking HR's EMPLOYEES grant hides EMPLOYEES from hr.user within the TTL, with no re-embedding.

    The points and their vectors stay as they were: access is checked at read time, not
    baked into the index. One ``grant.revoked`` row is audited. In process, every text
    embedded meanwhile is the poll's own query. The teardown grants it again and waits
    until hr.user finds EMPLOYEES, so later tests see the corpus's access.

    Mutants killed: a context cache that never expires, so the revocation never reaches
    the cached context and EMPLOYEES stays; a revocation that answers 204 and changes nothing.
    """
    assert await _finds_employees(target, expected=True)()
    grant_id = await _hr_employees_grant_id(target)
    assert grant_id is not None, "HR lacks its EMPLOYEES reader grant before the test"
    points = await target.point_count(TENANT_A)
    sample = await target.sample_vector(TENANT_A)
    revoked_rows = await target.audit_count("grant.revoked")
    embedded = target.embedded_inputs()
    already_embedded = None if embedded is None else len(embedded)

    async with AsyncExitStack() as undo:
        undo.push_async_callback(_regrant_hr_employees, target)
        await remove(_admin(target), f"{ADMIN}/grants/{grant_id}")
        await _wait_past_cache(
            target,
            _finds_employees(target, expected=False),
            what="hr.user losing CANARY-EMPLOYEES",
        )

        assert await target.point_count(TENANT_A) == points
        assert await target.sample_vector(TENANT_A) == sample
        assert await target.audit_count("grant.revoked") == revoked_rows + 1
        embedded = target.embedded_inputs()
        if embedded is not None and already_embedded is not None:
            assert set(embedded[already_embedded:]) <= {"CANARY-EMPLOYEES"}


async def test_demo_revoked_key_401_within_ttl(target: E2eTarget) -> None:
    """A key the admin revokes answers 401 within the TTL, with the one 401 envelope.

    A search with it then gets the 401 and no ``items``.

    Mutant killed: a revocation the key check never sees, so the revoked key keeps
    answering 200 from its cached context.
    """
    admin = _admin(target)
    async with AsyncExitStack() as undo:
        issued = await issue_temporary_key(
            undo, admin, target.references.user_ids["eng.user@example.com"], f"demo-eng-{RUN_TOKEN}"
        )
        client = target.client(None, raw_authorization=f"Bearer {issued['secret']}")
        assert (await client.get("/v1/me")).status_code == httpx.codes.OK

        await remove(admin, f"{ADMIN}/keys/{issued['key_id']}")

        async def refused() -> bool:
            """Tell whether the revoked key's ``GET /v1/me`` answers 401."""
            return (await client.get("/v1/me")).status_code == httpx.codes.UNAUTHORIZED

        await _wait_past_cache(target, refused, what="the revoked key answering 401")
        search = await client.post("/v1/search", json={"query": "CANARY-TECH"})
    assert search.status_code == httpx.codes.UNAUTHORIZED
    assert envelope(search) == {
        "code": "unauthenticated",
        "message": "missing or invalid credentials",
        "details": None,
    }
    assert "items" not in search.json()
