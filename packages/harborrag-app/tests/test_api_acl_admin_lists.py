"""The ``/v1/admin`` access lists, cut to the caller's grants, and ``explain``.

The store holds the whole canary corpus plus a project admin of ``canary-internal-eng`` and
an admin of TENANT-B, so every list has rows its caller must not see. Each security test
names the mutant it kills.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace

import pytest
from app_test_access import NOT_FOUND, AccessFixture, access_fixture, envelope
from app_test_fixtures import MockAppService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.pagination import MAX_LIMIT
from harborrag_app.api.settings import ApiSettings
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security.access_admin import MAX_ADMIN_PAGE_LIMIT
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    CanaryGrant,
    CanaryGroup,
    CanaryKey,
    canary_source_id,
    grant_target,
)
from harborrag_core.security.grants import CallerKind, GrantRole

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ADMIN = "/v1/admin"
EMPLOYEES_SOURCE = canary_source_id("employees")
UNKNOWN_USER_ID = "usr_" + "0" * 32
UNKNOWN_GROUP_ID = "grp_" + "0" * 32
UNKNOWN_DOCUMENT_ID = "doc_canary_unknown"
TENANT_B_NAMES = (TENANT_B, "B-Staff", "B-Admins", PROJECT_B, canary_source_id("tenantb"))
LISTS_CORPUS = replace(
    CANARY_CORPUS,
    groups=(
        *CANARY_CORPUS.groups,
        CanaryGroup("Internal-Admins", TENANT_A),
        CanaryGroup("Architects", TENANT_A),
        CanaryGroup("Grantless", TENANT_A),
        CanaryGroup("B-Admins", TENANT_B),
    ),
    grants=(
        *CANARY_CORPUS.grants,
        CanaryGrant("Internal-Admins", GrantRole.ADMIN, TENANT_A, project_key=PROJECT_INTERNAL),
        CanaryGrant("Architects", GrantRole.READER, TENANT_A, source_key="arch"),
        CanaryGrant("B-Admins", GrantRole.ADMIN, TENANT_B),
    ),
    keys=(
        *CANARY_CORPUS.keys,
        CanaryKey(
            "internal.admin",
            CallerKind.USER,
            TENANT_A,
            ("Internal-Admins",),
            "internal.admin@example.com",
        ),
        CanaryKey(
            "tenantb.admin", CallerKind.USER, TENANT_B, ("B-Admins",), "tenantb.admin@example.com"
        ),
    ),
    expected=(),
)
"""The canary corpus plus a project admin, a TENANT-B admin and two member-less groups.

``internal.admin`` holds admin on ``canary-internal-eng`` only. ``Architects`` holds a
grant on the ``arch`` source inside that project and has no member, so the project
admin's grant list holds grants of groups it is not in. ``Grantless`` holds no grant.
``tenantb.admin`` holds admin on TENANT-B, which has two users.
"""
LIST_ID_FIELDS = {"/users": "user_id", "/groups": "group_id", "/keys": "key_id"}
KEY_FIELDS = {
    "key_id",
    "owner_kind",
    "owner_id",
    "name",
    "environment",
    "created_at",
    "expires_at",
    "revoked_at",
}
"""The fields of one listed key, spelled out so a field added to the model fails the test."""


@pytest.fixture
def access() -> AccessFixture:
    """The keys of ``LISTS_CORPUS``, for every test of this module."""
    return access_fixture(LISTS_CORPUS)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """An app whose lifespan composes the fixture's access and access admin services."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (MockAppService(), "test"))
    return create_fastapi_app(ApiSettings())


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client of ``app`` with its lifespan running."""
    with TestClient(app) as test_client:
        yield test_client


def _get(
    client: TestClient, access: AccessFixture, key_name: str, path: str, **params: str | int
) -> Response:
    """Send ``GET /v1/admin<path>`` with the key ``key_name`` and the query ``params``."""
    return client.get(f"{ADMIN}{path}", params=params, headers=access.headers(key_name))


def _page_ids(response: Response, id_field: str) -> list[str]:
    """Require a ``200`` page and return the ``id_field`` of each of its items, in order."""
    assert response.status_code == 200, response.text
    return [item[id_field] for item in response.json()["items"]]


def _tenant_rows(access: AccessFixture, tenant_id: str) -> dict[str, list[str]]:
    """Return the sorted user, group and key IDs of one tenant, keyed by list path."""
    keys = [key for key in LISTS_CORPUS.keys if key.tenant_id == tenant_id]
    groups = [group for group in LISTS_CORPUS.groups if group.tenant_id == tenant_id]
    return {
        "/users": sorted(
            access.store.user_id(key.name) for key in keys if key.kind is CallerKind.USER
        ),
        "/groups": sorted(access.store.group_id(group.name) for group in groups),
        "/keys": sorted(access.store.key_id(key.name) for key in keys),
    }


def _grant_rows(
    access: AccessFixture, tenant_id: str, project_id: str | None = None
) -> set[tuple[str, str | None, str | None, str]]:
    """Return ``(group_id, project_id, source_id, role)`` of the corpus grants in a tenant.

    Args:
        access: Fixture whose store gave the groups their IDs.
        tenant_id: Tenant whose grants to return.
        project_id: Only the grants inside this project, or ``None`` for every grant.

    Returns:
        One tuple per grant.
    """
    rows: set[tuple[str, str | None, str | None, str]] = set()
    for grant in LISTS_CORPUS.grants:
        target = grant_target(LISTS_CORPUS, grant)
        if target.tenant_id == tenant_id and project_id in (None, target.project_id):
            group_id = access.store.group_id(grant.group_name)
            rows.add((group_id, target.project_id, target.source_id, grant.role.value))
    return rows


def _listed_grants(response: Response) -> set[tuple[str, str | None, str | None, str]]:
    """Require a ``200`` page of grants by grant ID and return each one's group, target and role."""
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert _page_ids(response, "grant_id") == sorted(item["grant_id"] for item in items)
    return {
        (item["group_id"], item["project_id"], item["source_id"], item["role"]) for item in items
    }


def _employees_document_id(access: AccessFixture) -> str:
    """Return the ID of the EMPLOYEES source's canary document."""
    return access.store.document("employees", CANARY_DOCUMENT_NAME).document_id


def _explain(client: TestClient, access: AccessFixture, user_id: str, document_id: str) -> Response:
    """Ask ``acl.admin``'s key whether ``user_id`` may read ``document_id``."""
    return _get(
        client, access, "acl.admin", "/access/explain", user_id=user_id, document_id=document_id
    )


def test_explain_eng_user_employees_not_allowed_no_grant(
    client: TestClient, access: AccessFixture
) -> None:
    """Explain denies eng.user the EMPLOYEES canary and names no grant.

    Mutant killed: ``explain`` deciding with the actor's grants instead of the subject's,
    which would allow it through acl.admin's tenant admin grant.
    """
    response = _explain(
        client, access, access.store.user_id("eng.user"), _employees_document_id(access)
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "allowed": False,
        "grant_id": None,
        "labels": {
            "tenant_id": "CANARY-TENANT-A",
            "project_id": "canary-project-a",
            "source_id": "src_canary_employees",
        },
    }


def test_explain_hr_user_employees_names_hr_employees_grant(
    client: TestClient, access: AccessFixture
) -> None:
    """Explain allows hr.user the EMPLOYEES canary through HR's EMPLOYEES grant, not an RECRUITING one.

    hr.user's RECRUITING grants, HR's and Recruitment's, have lower grant IDs than the EMPLOYEES grant.
    Mutant killed: ``explain`` naming the subject's lowest grant ID whatever it covers,
    which would name an RECRUITING grant.
    """
    me = client.get("/v1/me", headers=access.headers("hr.user"))
    assert me.status_code == 200, me.text
    grants = me.json()["grants"]
    [hr_employees] = [
        grant["grant_id"] for grant in grants if grant["source_id"] == EMPLOYEES_SOURCE
    ]
    recruiting = [
        grant["grant_id"]
        for grant in grants
        if grant["source_id"] == canary_source_id("recruiting")
    ]

    response = _explain(
        client, access, access.store.user_id("hr.user"), _employees_document_id(access)
    )

    assert len(recruiting) == 2
    assert max(recruiting) < hr_employees
    assert response.status_code == 200, response.text
    assert response.json() == {
        "allowed": True,
        "grant_id": hr_employees,
        "labels": {
            "tenant_id": TENANT_A,
            "project_id": "canary-project-a",
            "source_id": EMPLOYEES_SOURCE,
        },
    }


def _explain_target(case: str, access: AccessFixture) -> tuple[str, str]:
    """Return the user and the document ``case`` asks about."""
    store = access.store
    eng_user = store.user_id("eng.user")
    match case:
        case "unknown_user":
            return UNKNOWN_USER_ID, _employees_document_id(access)
        case "tenantb_user":
            return store.user_id("tenantb.user"), _employees_document_id(access)
        case "unknown_document":
            return eng_user, UNKNOWN_DOCUMENT_ID
        case "tenantb_document":
            return eng_user, store.document("tenantb", CANARY_DOCUMENT_NAME).document_id
    raise LookupError(case)


@pytest.mark.parametrize(
    "case", ["unknown_user", "tenantb_user", "unknown_document", "tenantb_document"]
)
def test_explain_unknown_or_foreign_subject_or_document_is_identical_404(
    client: TestClient, access: AccessFixture, case: str
) -> None:
    """TENANT-B's user and document look like IDs that name nothing.

    Every case answers the one not-found envelope and names no TENANT-B item. Mutants
    killed: a foreign document answering 403 or showing its labels, which confirms that
    it exists, and a user lookup without its tenant.
    """
    response = _explain(client, access, *_explain_target(case, access))

    assert response.status_code == 404, response.text
    assert envelope(response) == NOT_FOUND
    assert not [name for name in TENANT_B_NAMES if name in response.text]


def test_lists_are_cut_to_the_callers_grants(client: TestClient, access: AccessFixture) -> None:
    """acl.admin lists CANARY-TENANT-A's rows only, and a project admin only its covered grants.

    TENANT-B has users, groups, members, grants and keys of its own. The project admin's
    covered grants include those of Engineering and Architects, groups it is not in.
    Mutants killed: a list with no tenant filter, a member list that reads another
    tenant's group, and a grant list without the coverage check or of the caller's own
    grants only.
    """
    tenant_a = _tenant_rows(access, TENANT_A)
    hr_group = access.store.group_id("HR")
    b_staff = access.store.group_id("B-Staff")

    listed = {
        path: _page_ids(_get(client, access, "acl.admin", path), id_field)
        for path, id_field in LIST_ID_FIELDS.items()
    }
    members = _get(client, access, "acl.admin", f"/groups/{hr_group}/members")
    foreign_members = _get(client, access, "acl.admin", f"/groups/{b_staff}/members")
    all_grants = _get(client, access, "acl.admin", "/grants")
    project_grants = _get(client, access, "internal.admin", "/grants")

    assert listed == tenant_a
    assert _page_ids(members, "user_id") == [access.store.user_id("hr.user")]
    assert foreign_members.status_code == 404
    assert envelope(foreign_members) == NOT_FOUND
    assert _listed_grants(all_grants) == _grant_rows(access, TENANT_A)
    assert _listed_grants(project_grants) == _grant_rows(access, TENANT_A, PROJECT_INTERNAL)
    assert len(_grant_rows(access, TENANT_A, PROJECT_INTERNAL)) == 3
    assert not [name for name in TENANT_B_NAMES if name in all_grants.text]


def test_grant_list_of_one_group_is_cut_and_a_foreign_group_looks_unknown(
    client: TestClient, access: AccessFixture
) -> None:
    """``?group_id=`` keeps one group's covered grants; TENANT-B's group answers as unknown.

    The project admin sees Engineering's grant on its project, not its tech grant, and an
    empty page for HR, a group of its tenant whose grants it does not cover, as the
    ruling on this probe accepts. ``Grantless`` holds no grant and gets an empty page too.
    The project admin gets the same 404 as ``acl.admin`` for TENANT-B's group and an
    unknown one. Mutants killed: the group filter ignored; the group check skipped, which
    answers a foreign group with an empty page instead of the not-found error, for a
    project admin as well; and a reader that drops a group holding no grant, which
    answers ``Grantless`` as unknown.
    """
    engineering = access.store.group_id("Engineering")

    one_group = _get(client, access, "internal.admin", "/grants", group_id=engineering)
    uncovered = _get(
        client, access, "internal.admin", "/grants", group_id=access.store.group_id("HR")
    )
    grantless = _get(
        client, access, "acl.admin", "/grants", group_id=access.store.group_id("Grantless")
    )
    foreign = _get(
        client, access, "acl.admin", "/grants", group_id=access.store.group_id("B-Staff")
    )
    unknown = _get(client, access, "acl.admin", "/grants", group_id=UNKNOWN_GROUP_ID)
    project_admin_foreign = _get(
        client, access, "internal.admin", "/grants", group_id=access.store.group_id("B-Staff")
    )
    project_admin_unknown = _get(
        client, access, "internal.admin", "/grants", group_id=UNKNOWN_GROUP_ID
    )

    assert _listed_grants(one_group) == {(engineering, PROJECT_INTERNAL, None, "reader")}
    assert _page_ids(uncovered, "grant_id") == []
    assert _page_ids(grantless, "grant_id") == []
    assert (foreign.status_code, unknown.status_code) == (404, 404)
    assert envelope(foreign) == envelope(unknown) == NOT_FOUND
    assert (project_admin_foreign.status_code, project_admin_unknown.status_code) == (404, 404)
    assert envelope(project_admin_foreign) == envelope(project_admin_unknown) == NOT_FOUND


def test_key_list_never_returns_a_secret(client: TestClient, access: AccessFixture) -> None:
    """``GET /keys`` after ``POST /keys`` holds neither the secret shown once nor its hash.

    Each item has exactly the ``KEY_FIELDS``. Leaks are counted, so a failure never
    prints the secret. Mutant killed: the list maps through a model that carries the
    secret or the stored hash.
    """
    admin = access.headers("acl.admin")
    body = {"user_id": access.store.user_id("eng.user"), "name": "eng-listed", "expires_in_days": 7}

    issued = client.post(f"{ADMIN}/keys", json=body, headers=admin)
    listed = client.get(f"{ADMIN}/keys", headers=admin)

    assert (issued.status_code, listed.status_code) == (201, 200)
    key_id = issued.json()["key_id"]
    secret = issued.json()["secret"]
    stored = asyncio.run(access.store.load_key(ApiKeyId(key_id)))
    assert stored is not None
    items = listed.json()["items"]
    assert key_id in [item["key_id"] for item in items]
    assert [set(item) for item in items] == [KEY_FIELDS] * len(items)
    leaked = sum(
        part in listed.text for part in (secret, secret.partition(".")[2], stored.secret_hash)
    )
    assert leaked == 0


def test_list_paging_caps_limit_and_reads_a_foreign_cursor_as_a_position(
    client: TestClient, access: AccessFixture
) -> None:
    """``?limit=101`` and a made-up cursor are 422s; another tenant's cursor reveals nothing.

    Ruling PR6-R2: a cursor is only a position. TENANT-B's admin pages its two users one
    at a time, and acl.admin replays that cursor: the page holds exactly CANARY-TENANT-A's
    users after it, possibly none, and no TENANT-B row. Mutants killed: the cursor decoded
    into a cross-tenant read, which lists TENANT-B's other user; the page size left
    uncapped by both the query and the service; and a cursor of any shape accepted.
    """
    tenant_a_users = _tenant_rows(access, TENANT_A)["/users"]
    tenant_b_users = _tenant_rows(access, TENANT_B)["/users"]

    too_big = _get(client, access, "acl.admin", "/users", limit=101)
    made_up = _get(client, access, "acl.admin", "/users", cursor="made-up-cursor")
    tenant_b_page = _get(client, access, "tenantb.admin", "/users", limit=1)
    assert tenant_b_page.status_code == 200, tenant_b_page.text
    cursor = tenant_b_page.json()["next_cursor"]
    replayed = _get(client, access, "acl.admin", "/users", cursor=cursor)

    assert (too_big.status_code, made_up.status_code) == (422, 422)
    assert [issue["field"] for issue in too_big.json()["error"]["details"]] == ["limit"]
    assert envelope(made_up)["code"] == "validation_error"
    assert [issue["field"] for issue in made_up.json()["error"]["details"]] == ["cursor"]
    assert "made-up-cursor" not in made_up.text
    assert cursor == tenant_b_users[0]
    replayed_ids = _page_ids(replayed, "user_id")
    assert replayed_ids == [user_id for user_id in tenant_a_users if user_id > cursor]
    assert not set(replayed_ids) & set(tenant_b_users)


def test_list_paging_replays_a_well_formed_cursor_naming_no_row_as_a_position(
    client: TestClient, access: AccessFixture
) -> None:
    """A well-formed ``usr_`` cursor of no row pages after it within the actor's tenant.

    Ruling PR6-R2. acl.admin replays ``usr_`` and 32 zeros, which sorts before every ID:
    the page holds every CANARY-TENANT-A user and no TENANT-B row. Mutant killed: a foreign
    cursor ending the list or restarting at page 1, which answers an empty page or
    changes the rows.
    """
    tenant_a_users = _tenant_rows(access, TENANT_A)["/users"]
    tenant_b_users = _tenant_rows(access, TENANT_B)["/users"]

    replayed = _get(client, access, "acl.admin", "/users", cursor=UNKNOWN_USER_ID)

    assert replayed.status_code == 200, replayed.text
    replayed_ids = _page_ids(replayed, "user_id")
    assert replayed_ids == tenant_a_users
    assert not set(replayed_ids) & set(tenant_b_users)


def test_app_page_limit_equals_the_core_admin_page_limit() -> None:
    """The HTTP ``limit`` cap is the cap the access admin use cases enforce.

    Mutant killed: the two caps drifting apart, which lets a ``limit`` pass the query
    check and then fail as a 422 from the service, or hides a lower service cap.
    """
    assert MAX_LIMIT == MAX_ADMIN_PAGE_LIMIT


def test_grant_list_of_an_actor_with_no_grant_is_404(
    client: TestClient, access: AccessFixture
) -> None:
    """A key whose user holds no grant gets 404 from ``GET /grants``, as for a missing item.

    Ruling PR6-R5. Mutant killed: the grant list answering 403 to an actor none of whose
    grants reach its tenant, which would tell it that the tenant has grants.
    """
    response = _get(client, access, "nogroup.user", "/grants")

    assert response.status_code == 404, response.text
    assert envelope(response) == NOT_FOUND
