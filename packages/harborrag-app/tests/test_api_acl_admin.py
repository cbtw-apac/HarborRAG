"""The ``/v1/admin`` access routes that write, and ``explain``, over the in-memory store.

Apps come from ``create_fastapi_app`` with ``ADMIN_CORPUS``'s keys. ``acl.admin`` stands for
the key the CLI bootstrap hands out. A reader's key is refused on every access route, the
lists included; ``test_api_acl_admin_lists`` covers what the lists show. Each security test
names the mutant it kills.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest
from app_test_access import (
    FORBIDDEN,
    NOT_FOUND,
    AccessFixture,
    access_fixture,
    admin_fixture,
    bearer,
    envelope,
)
from app_test_fixtures import MockAppService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import api_routes
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations.contract import OPERATIONS, TargetCheck
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security.access_admin import LAST_ADMIN_MESSAGE, AuditAction
from harborrag_core.security.access_rules import Action
from harborrag_core.security.api_keys import KEY_ID_LENGTH
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_source_id,
)
from harborrag_engine.security.access_admin_service import AccessAdminService

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ADMIN = "/v1/admin"
_ACCESS = Action.MANAGE_ACCESS
_USE_CASE = TargetCheck.USE_CASE
EMPLOYEES_SOURCE = canary_source_id("employees")
UNKNOWN_GROUP_ID = "grp_" + "0" * 32
UNKNOWN_USER_ID = "usr_" + "0" * 32
UNKNOWN_GRANT_ID = "gnt_" + "0" * 32
UNKNOWN_KEY_ID = "0" * KEY_ID_LENGTH
UNKNOWN_PROJECT_ID = "canary-unknown-project"
UNKNOWN_SOURCE_ID = "src_canary_unknown"
TENANT_B_NAMES = (TENANT_B, "B-Staff", PROJECT_B, "Project B", canary_source_id("tenantb"))
FULL_CORPUS = pytest.mark.parametrize("access", [CANARY_CORPUS], ids=["full_corpus"], indirect=True)
"""Runs a test on the whole canary corpus, with HR, hr.user and TENANT-B's rows."""


@pytest.fixture
def access(request: pytest.FixtureRequest) -> AccessFixture:
    """``admin_fixture``'s keys, or a whole corpus's when a test passes one indirectly."""
    corpus = getattr(request, "param", None)
    return admin_fixture() if corpus is None else access_fixture(corpus)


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


@dataclass(frozen=True)
class _Call:
    """One request to an access route.

    Attributes:
        method: HTTP method.
        path: Path under ``/v1/admin``.
        body: JSON body, or ``None`` for none.
        params: Query parameters.
    """

    method: str
    path: str
    body: dict[str, object] | None = None
    params: dict[str, str] = field(default_factory=dict)

    def send(self, client: TestClient, headers: dict[str, str]) -> Response:
        """Send the request with ``headers``."""
        return client.request(
            self.method, f"{ADMIN}{self.path}", json=self.body, params=self.params, headers=headers
        )


def _created(client: TestClient, headers: dict[str, str], call: _Call, id_field: str) -> str:
    """Send ``call``, require ``201`` and return the new record's ID."""
    response = call.send(client, headers)
    assert response.status_code == 201, response.text
    created: str = response.json()[id_field]
    return created


def _employees_document_id(access: AccessFixture) -> str:
    """Return the ID of the EMPLOYEES source's canary document."""
    return access.store.document("employees", CANARY_DOCUMENT_NAME).document_id


def _me_grants(client: TestClient, headers: dict[str, str]) -> list[dict[str, str]]:
    """Return the grants ``GET /v1/me`` lists for a key, which also caches its context."""
    response = client.get("/v1/me", headers=headers)
    assert response.status_code == 200, response.text
    grants: list[dict[str, str]] = response.json()["grants"]
    return grants


def _grant_ids(client: TestClient, access: AccessFixture, key_name: str) -> list[str]:
    """Return the IDs of the grants the caller of ``key_name`` holds, by ``GET /v1/me``."""
    return [grant["grant_id"] for grant in _me_grants(client, access.headers(key_name))]


def _bypass_call(route: str, client: TestClient, access: AccessFixture) -> _Call:
    """Return a request to ``route`` that a tenant admin's key would have applied."""
    if route in DELETE_ROUTES:
        return _delete_bypass_call(route, client, access)
    if route in LIST_ROUTES:
        return _list_bypass_call(route, access)
    store = access.store
    engineering = store.group_id("Engineering")
    match route:
        case "create_user":
            return _Call("POST", "/users", {"email": "new.person@example.com", "display_name": "N"})
        case "create_group":
            return _Call("POST", "/groups", {"name": "New-Group"})
        case "add_member":
            user_id = store.user_id("nogroup.user")
            return _Call("POST", f"/groups/{engineering}/members", {"user_id": user_id})
        case "create_grant":
            return _Call("POST", "/grants", {"group_id": engineering, "role": "reader"})
        case "issue_key":
            body = {
                "user_id": store.user_id("eng.user"),
                "name": "eng-laptop",
                "expires_in_days": 7,
            }
            return _Call("POST", "/keys", body)
        case "explain_access":
            params = {
                "user_id": store.user_id("eng.user"),
                "document_id": _employees_document_id(access),
            }
            return _Call("GET", "/access/explain", params=params)
    raise LookupError(route)


def _delete_bypass_call(route: str, client: TestClient, access: AccessFixture) -> _Call:
    """Return a DELETE to ``route`` that a tenant admin's key would have applied.

    ``delete_group`` gets a group with nothing in it, created first by ``acl.admin``, and
    ``revoke_grant`` names a grant of ``eng.user``'s own group, so its actor check decides.
    """
    store = access.store
    match route:
        case "delete_group":
            unused = _Call("POST", "/groups", {"name": "Unused-Group"})
            group_id = _created(client, access.headers("acl.admin"), unused, "group_id")
            return _Call("DELETE", f"/groups/{group_id}")
        case "remove_member":
            engineering = store.group_id("Engineering")
            return _Call("DELETE", f"/groups/{engineering}/members/{store.user_id('eng.user')}")
        case "revoke_grant":
            return _Call("DELETE", f"/grants/{_grant_ids(client, access, 'eng.user')[0]}")
        case "revoke_key":
            return _Call("DELETE", f"/keys/{store.key_id('nogroup.user')}")
    raise LookupError(route)


def _list_bypass_call(route: str, access: AccessFixture) -> _Call:
    """Return a GET of ``route`` that a tenant admin's key would have answered.

    ``list_grants`` is checked by its use case: ``eng.user``'s reader grants reach the
    tenant without an admin grant, so it answers 403, not 404.
    """
    match route:
        case "list_users":
            return _Call("GET", "/users")
        case "list_groups":
            return _Call("GET", "/groups")
        case "list_members":
            return _Call("GET", f"/groups/{access.store.group_id('Engineering')}/members")
        case "list_grants":
            return _Call("GET", "/grants")
        case "list_keys":
            return _Call("GET", "/keys")
    raise LookupError(route)


DELETE_ROUTES = ("delete_group", "remove_member", "revoke_grant", "revoke_key")
LIST_ROUTES = ("list_users", "list_groups", "list_members", "list_grants", "list_keys")
BYPASS_ROUTES = (
    "create_user",
    "list_users",
    "create_group",
    "list_groups",
    "delete_group",
    "add_member",
    "list_members",
    "remove_member",
    "create_grant",
    "list_grants",
    "revoke_grant",
    "issue_key",
    "list_keys",
    "revoke_key",
    "explain_access",
)


def test_admin_flow_creates_each_record_with_its_id(
    client: TestClient, access: AccessFixture
) -> None:
    """The bootstrap admin's key builds a reader whose new key works at once.

    Mutants killed: a route that writes nothing or two audit rows, a key shown without
    ``Cache-Control: no-store``, and ``explain`` blind to the grant just made.
    """
    admin = access.headers("acl.admin")
    audit_before = len(access.store.audit)

    user_id = _created(
        client,
        admin,
        _Call("POST", "/users", {"email": "hr.user@example.com", "display_name": "HR User"}),
        "user_id",
    )
    group_id = _created(client, admin, _Call("POST", "/groups", {"name": "HR"}), "group_id")
    member = _Call("POST", f"/groups/{group_id}/members", {"user_id": user_id}).send(client, admin)
    grant_body = {
        "group_id": group_id,
        "project_id": PROJECT_A,
        "source_id": EMPLOYEES_SOURCE,
        "role": "reader",
    }
    grant_id = _created(client, admin, _Call("POST", "/grants", grant_body), "grant_id")
    key_body = {"user_id": user_id, "name": "hr-laptop", "expires_in_days": 7}
    key = _Call("POST", "/keys", key_body).send(client, admin)

    assert (user_id[:4], group_id[:4], grant_id[:4]) == ("usr_", "grp_", "gnt_")
    assert (member.status_code, member.json()) == (201, {"group_id": group_id, "user_id": user_id})
    assert key.status_code == 201, key.text
    issued = key.json()
    assert issued["secret"].startswith("hrk_dev_v1_")
    assert key.headers["Cache-Control"] == "no-store"
    written = access.store.audit[audit_before:]
    assert [entry.action for entry in written] == [
        AuditAction.USER_ADDED,
        AuditAction.GROUP_CREATED,
        AuditAction.MEMBER_ADDED,
        AuditAction.GRANT_ADDED,
        AuditAction.KEY_ISSUED,
    ]
    assert {entry.actor_key_id for entry in written} == {access.store.key_id("acl.admin")}

    me = client.get("/v1/me", headers=bearer(issued["secret"]))
    explained = _Call(
        "GET",
        "/access/explain",
        params={"user_id": user_id, "document_id": _employees_document_id(access)},
    ).send(client, admin)

    assert me.status_code == 200, me.text
    caller = me.json()
    assert (caller["user_id"], caller["key_id"]) == (user_id, issued["key_id"])
    assert caller["group_ids"] == [group_id]
    assert [(grant["grant_id"], grant["source_id"]) for grant in caller["grants"]] == [
        (grant_id, EMPLOYEES_SOURCE)
    ]
    assert explained.status_code == 200, explained.text
    assert explained.json() == {
        "allowed": True,
        "grant_id": grant_id,
        "labels": {"tenant_id": TENANT_A, "project_id": PROJECT_A, "source_id": EMPLOYEES_SOURCE},
    }
    assert len(access.store.audit) == audit_before + 5


@pytest.mark.parametrize("route", BYPASS_ROUTES)
def test_bypass_reader_key_on_admin_route_is_forbidden_nothing_written(
    client: TestClient, access: AccessFixture, route: str
) -> None:
    """A reader's key on an access route gets 403 and writes nothing.

    The same request with the tenant admin's key then succeeds, so only the actor check
    stands between the reader and the change or the list. ``create_grant``,
    ``list_grants``, ``revoke_grant`` and ``explain_access`` are checked by the use case,
    and ``revoke_grant`` names a grant of the reader's own group. Mutant killed: the use
    case's actor check skipped on a USE_CASE route, which would answer 201, 204 or 200.
    """
    call = _bypass_call(route, client, access)
    before = access.store.row_counts()

    refused = call.send(client, access.headers("eng.user"))
    after_refusal = access.store.row_counts()
    applied = call.send(client, access.headers("acl.admin"))

    assert refused.status_code == 403
    assert envelope(refused) == FORBIDDEN
    assert after_refusal == before
    assert applied.status_code in {200, 201, 204}, applied.text


def test_bypass_cases_cover_every_served_access_route(app: FastAPI) -> None:
    """Every served access route, and every route whose use case checks it, has a case.

    The other walks skip ``USE_CASE`` routes, because their sample bodies fail validation
    before the use case runs. Mutants killed: an access route served without a reader-key
    case, and a ``USE_CASE`` route of another action that no test sends a reader's key.
    """
    served = {
        route.name: OPERATIONS[route.name].access
        for route in api_routes(app.routes)
        if route.name in OPERATIONS
    }
    access_routes = {name for name, access in served.items() if access.action is _ACCESS}
    use_case_routes = {name for name, access in served.items() if access.target is _USE_CASE}

    assert access_routes == set(BYPASS_ROUTES)
    assert use_case_routes <= set(BYPASS_ROUTES)


def test_no_group_key_on_admin_route_is_not_found(
    client: TestClient, access: AccessFixture
) -> None:
    """A key whose user is in no group gets 404 from ``POST /grants``, as for a missing item.

    Mutant killed: the grant use case answering 403 to an actor none of whose grants
    reach the target, which would tell it that the tenant exists.
    """
    before = access.store.row_counts()

    response = _bypass_call("create_grant", client, access).send(
        client, access.headers("nogroup.user")
    )

    assert response.status_code == 404, response.text
    assert envelope(response) == NOT_FOUND
    assert access.store.row_counts() == before


def _duplicate_call(case: str, access: AccessFixture) -> tuple[_Call, str]:
    """Return a write of ``case`` and the field of its response that holds the new ID."""
    store = access.store
    engineering = store.group_id("Engineering")
    match case:
        case "user":
            body = {"email": "dup.person@example.com", "display_name": "Dup Person"}
            return _Call("POST", "/users", body), "user_id"
        case "group":
            return _Call("POST", "/groups", {"name": "Dup-Group"}), "group_id"
        case "member":
            body = {"user_id": store.user_id("nogroup.user")}
            return _Call("POST", f"/groups/{engineering}/members", body), ""
        case "grant":
            body = {
                "group_id": engineering,
                "project_id": PROJECT_A,
                "source_id": EMPLOYEES_SOURCE,
                "role": "reader",
            }
            return _Call("POST", "/grants", body), "grant_id"
    raise LookupError(case)


@pytest.mark.parametrize("case", ["user", "group", "member", "grant"])
def test_duplicate_writes_are_409_naming_the_existing_id(
    client: TestClient, access: AccessFixture, case: str
) -> None:
    """A repeated write gets 409 naming the first one's ID, and adds no audit row.

    Mutant killed: the refused write still adds an audit row.
    """
    call, id_field = _duplicate_call(case, access)
    admin = access.headers("acl.admin")
    audit_before = len(access.store.audit)

    first = call.send(client, admin)
    second = call.send(client, admin)

    assert first.status_code == 201, first.text
    created = first.json()
    first_id = created[id_field] if id_field else f"{created['group_id']}:{created['user_id']}"
    assert second.status_code == 409, second.text
    assert envelope(second)["code"] == "already_exists"
    assert second.json()["error"]["details"] == {"existing_id": first_id}
    assert len(access.store.audit) == audit_before + 1


def _reference_call(case: str, access: AccessFixture) -> tuple[_Call, str]:
    """Return a grant naming an unknown or foreign group, project or source, and its field."""
    store = access.store
    hr = store.group_id("HR")
    match case:
        case "unknown_group":
            body = {"group_id": UNKNOWN_GROUP_ID, "role": "reader"}
            return _Call("POST", "/grants", body), "group_id"
        case "tenantb_group":
            body = {"group_id": store.group_id("B-Staff"), "role": "reader"}
            return _Call("POST", "/grants", body), "group_id"
        case "unknown_project" | "tenantb_project":
            project_id = UNKNOWN_PROJECT_ID if case == "unknown_project" else PROJECT_B
            body = {"group_id": hr, "project_id": project_id, "role": "reader"}
            return _Call("POST", "/grants", body), "project_id"
        case "unknown_source" | "tenantb_source":
            source_id = (
                UNKNOWN_SOURCE_ID if case == "unknown_source" else canary_source_id("tenantb")
            )
            body = {
                "group_id": hr,
                "project_id": PROJECT_A,
                "source_id": source_id,
                "role": "reader",
            }
            return _Call("POST", "/grants", body), "source_id"
    raise LookupError(case)


@pytest.mark.parametrize("access", [CANARY_CORPUS], ids=["full_corpus"], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "unknown_group",
        "tenantb_group",
        "unknown_project",
        "tenantb_project",
        "unknown_source",
        "tenantb_source",
    ],
)
def test_body_reference_unknown_or_foreign_is_identical_422(
    client: TestClient, access: AccessFixture, case: str
) -> None:
    """A grant naming another tenant's group, project or source looks like one naming nothing.

    The full corpus holds TENANT-B's group, project and source. Each case's envelope equals the
    unknown ID's for the same field, and names no TENANT-B item. Mutant killed: a 404 or
    403 for a foreign reference, which would be an existence oracle.
    """
    admin = access.headers("acl.admin")
    call, field_name = _reference_call(case, access)
    unknown, _ = _reference_call(f"unknown_{field_name.removesuffix('_id')}", access)
    before = access.store.row_counts()

    response = call.send(client, admin)
    baseline = unknown.send(client, admin)

    assert response.status_code == 422, response.text
    assert envelope(response) == envelope(baseline)
    assert envelope(response)["code"] == "reference_not_found"
    assert response.json()["error"]["details"] == {"field": field_name}
    assert not [name for name in TENANT_B_NAMES if name in response.text]
    assert access.store.row_counts() == before


def _project_admin(client: TestClient, access: AccessFixture) -> dict[str, str]:
    """Create a user who is admin of ``canary-internal-eng`` and a reader in Engineering.

    Engineering's reader grant on the tech source lets this user reach
    ``canary-project-a``, so a grant there is refused as too low a role (403), not as
    missing (404).

    Args:
        client: Client of the app under test.
        access: Fixture whose ``acl.admin`` key creates the user.

    Returns:
        The headers of the user's new key.
    """
    admin = access.headers("acl.admin")
    group_id = _created(
        client, admin, _Call("POST", "/groups", {"name": "Internal-Admins"}), "group_id"
    )
    _created(
        client,
        admin,
        _Call(
            "POST",
            "/grants",
            {"group_id": group_id, "project_id": PROJECT_INTERNAL, "role": "admin"},
        ),
        "grant_id",
    )
    user_id = _created(
        client,
        admin,
        _Call("POST", "/users", {"email": "internal.admin@example.com", "display_name": "IA"}),
        "user_id",
    )
    for group in (group_id, access.store.group_id("Engineering")):
        _created(
            client,
            admin,
            _Call("POST", f"/groups/{group}/members", {"user_id": user_id}),
            "user_id",
        )
    secret = _created(
        client,
        admin,
        _Call(
            "POST", "/keys", {"user_id": user_id, "name": "internal-admin", "expires_in_days": 7}
        ),
        "secret",
    )
    return bearer(secret)


def test_grant_beyond_own_coverage_is_403(client: TestClient, access: AccessFixture) -> None:
    """Over HTTP, a project admin grants inside its project only.

    Mutant killed: the service checks ``reaches`` instead of ``covers``, which would let
    the tenant-wide grant through.
    """
    project_admin = _project_admin(client, access)
    readers = _created(
        client,
        access.headers("acl.admin"),
        _Call("POST", "/groups", {"name": "Internal-Readers"}),
        "group_id",
    )
    audit_before = len(access.store.audit)

    other_project = _Call(
        "POST", "/grants", {"group_id": readers, "project_id": PROJECT_A, "role": "reader"}
    ).send(client, project_admin)
    tenant_wide = _Call("POST", "/grants", {"group_id": readers, "role": "reader"}).send(
        client, project_admin
    )
    own_project = _Call(
        "POST", "/grants", {"group_id": readers, "project_id": PROJECT_INTERNAL, "role": "reader"}
    ).send(client, project_admin)

    assert [other_project.status_code, tenant_wide.status_code, own_project.status_code] == [
        403,
        403,
        201,
    ]
    assert envelope(other_project) == envelope(tenant_wide) == FORBIDDEN
    assert len(access.store.audit) == audit_before + 1


def test_key_lifetime_over_the_environment_cap_is_422(
    client: TestClient, access: AccessFixture
) -> None:
    """In dev a key lives at most 7 days, well inside the schema's 365.

    Mutant killed: the cap is the 365-day maximum instead of the environment's cap.
    """
    admin = access.headers("acl.admin")
    owner = access.store.user_id("eng.user")
    keys_before = access.store.row_counts()["acl_api_keys"]

    too_long = _Call(
        "POST", "/keys", {"user_id": owner, "name": "eng-long", "expires_in_days": 8}
    ).send(client, admin)
    keys_after_refusal = access.store.row_counts()["acl_api_keys"]
    at_cap = _Call(
        "POST", "/keys", {"user_id": owner, "name": "eng-week", "expires_in_days": 7}
    ).send(client, admin)

    assert too_long.status_code == 422
    assert envelope(too_long)["code"] == "validation_error"
    assert [issue["field"] for issue in too_long.json()["error"]["details"]] == ["lifetime"]
    assert keys_after_refusal == keys_before
    assert at_cap.status_code == 201, at_cap.text


def test_issued_secret_never_logged(
    client: TestClient,
    access: AccessFixture,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No log record of the request that issues a key holds its secret.

    The ``harborrag`` logger logs at DEBUG and propagates for the test, and a rejected
    key's event proves its records reach the capture. Mutant killed: the ``IssuedKey``
    or ``KeyIssuedOut`` repr is logged, or ``raw_key`` or ``secret`` loses ``repr=False``.
    """
    monkeypatch.setattr(logging.getLogger("harborrag"), "propagate", True)
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="harborrag")
    body = {"user_id": access.store.user_id("eng.user"), "name": "eng-logged", "expires_in_days": 1}

    issued = _Call("POST", "/keys", body).send(client, access.headers("acl.admin"))
    rejected = client.get("/v1/me", headers=bearer("hrk_dev_v1_not-a-key"))

    assert (issued.status_code, rejected.status_code) == (201, 401)
    assert "api.key_rejected" in caplog.text
    secret = issued.json()["secret"]
    leaked = sum(part in caplog.text for part in (secret, secret.partition(".")[2]))
    assert leaked == 0


def test_validation_error_never_echoes_the_submitted_value(
    client: TestClient, access: AccessFixture
) -> None:
    """A 422 names each failing field and its issue, never the email, name or key submitted.

    An unknown key is reported once at its parent, ``body``, with a fixed issue. Mutants
    killed: the validation handler copying pydantic's ``input`` into the issue, and the
    handler naming an unknown key by its location, which repeats the key.
    """
    admin = access.headers("acl.admin")
    email = "sentinel-7f3a-person.example.com"
    display_name = "Sentinel-7f3a-Display " * 10
    group_name = "Sentinel-7f3a-Group " * 6
    unknown_keys = {"sentinel-7f3a@example.com": 1, "Sentinel-7f3a-Name": "x"}

    user = _Call("POST", "/users", {"email": email, "display_name": display_name}).send(
        client, admin
    )
    group = _Call("POST", "/groups", {"name": group_name}).send(client, admin)
    extra = _Call(
        "POST", "/users", {"email": "extra.key@example.com", "display_name": "X", **unknown_keys}
    ).send(client, admin)

    assert extra.json()["error"]["details"] == [{"field": "body", "issue": "unknown field"}]
    for response, fields in (
        (user, ["email", "display_name"]),
        (group, ["name"]),
        (extra, ["body"]),
    ):
        assert response.status_code == 422, response.text
        details = response.json()["error"]["details"]
        assert [issue["field"] for issue in details] == fields
        assert all(set(issue) == {"field", "issue"} for issue in details)
        assert "Sentinel-7f3a" not in response.text
        assert "sentinel-7f3a" not in response.text


@dataclass
class _RecordingAdminResources:
    """Access admin resources that record the ``forget_key`` given and whether they closed.

    Attributes:
        service: Access admin service the app puts on its state.
        forget_key: What the lifespan passed to drop a key's cached contexts.
        closed: Whether ``aclose`` ran.
    """

    service: AccessAdminService
    forget_key: Callable[[ApiKeyId], None]
    closed: bool = False

    async def aclose(self) -> None:
        """Record the close."""
        self.closed = True


def test_lifespan_wires_the_admin_service_to_this_replicas_key_cache(
    app: FastAPI, access: AccessFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin service drops revoked keys from the app's own cache and closes at shutdown.

    Mutants killed: the admin service built with a ``forget_key`` of another access
    service, which would keep a revoked key working for the cache TTL, and the admin
    engine left open at shutdown.
    """
    opened: list[_RecordingAdminResources] = []

    def select(*, forget_key: Callable[[ApiKeyId], None]) -> _RecordingAdminResources:
        resources = _RecordingAdminResources(access.admin_service(forget_key), forget_key)
        opened.append(resources)
        return resources

    monkeypatch.setattr(api_app, "select_access_admin_service", select)

    with TestClient(app):
        assert [resources.forget_key for resources in opened] == [access.service.forget_key]
        assert app.state.access_admin_service is opened[0].service
        assert not opened[0].closed

    assert opened[0].closed


@FULL_CORPUS
def test_revoke_grant_is_204_one_audit_row_and_gone_after_ttl(
    client: TestClient, access: AccessFixture
) -> None:
    """A revoked grant stops ``explain`` at once and the cached key within 60 s.

    ``hr.user``'s context is cached before the revocation, so ``GET /v1/me`` still lists
    the grant at +59 s and no longer at +61 s. Mutants killed: a revoke that writes no
    audit row, and ``explain`` reading the subject's grants from a cache instead of
    ``caller_grants``, which would still say allowed.
    """
    admin = access.headers("acl.admin")
    hr = access.headers("hr.user")
    [employees_grant] = [
        grant["grant_id"]
        for grant in _me_grants(client, hr)
        if grant["source_id"] == EMPLOYEES_SOURCE
    ]
    explain = _Call(
        "GET",
        "/access/explain",
        params={
            "user_id": access.store.user_id("hr.user"),
            "document_id": _employees_document_id(access),
        },
    )
    allowed_before = explain.send(client, admin)
    audit_before = len(access.store.audit)

    revoked = _Call("DELETE", f"/grants/{employees_grant}").send(client, admin)
    allowed_after = explain.send(client, admin)
    access.monotonic.advance(59)
    listed_at_59 = [grant["grant_id"] for grant in _me_grants(client, hr)]
    access.monotonic.advance(2)
    listed_at_61 = [grant["grant_id"] for grant in _me_grants(client, hr)]

    assert (revoked.status_code, revoked.content) == (204, b"")
    written = access.store.audit[audit_before:]
    assert [(entry.action, entry.target_id) for entry in written] == [
        (AuditAction.GRANT_REVOKED, employees_grant)
    ]
    assert allowed_before.json()["allowed"] is True
    assert allowed_after.json() == {
        "allowed": False,
        "grant_id": None,
        "labels": {"tenant_id": TENANT_A, "project_id": PROJECT_A, "source_id": EMPLOYEES_SOURCE},
    }
    assert employees_grant in listed_at_59
    assert employees_grant not in listed_at_61


def _path_id_calls(kind: str, client: TestClient, access: AccessFixture) -> tuple[_Call, _Call]:
    """Return a DELETE of ``kind`` naming an unknown ID, and one naming TENANT-B's item."""
    store = access.store
    b_staff = store.group_id("B-Staff")
    match kind:
        case "grant":
            foreign_grant = _grant_ids(client, access, "tenantb.user")[0]
            return _Call("DELETE", f"/grants/{UNKNOWN_GRANT_ID}"), _Call(
                "DELETE", f"/grants/{foreign_grant}"
            )
        case "key":
            return _Call("DELETE", f"/keys/{UNKNOWN_KEY_ID}"), _Call(
                "DELETE", f"/keys/{store.key_id('tenantb.user')}"
            )
        case "group":
            return _Call("DELETE", f"/groups/{UNKNOWN_GROUP_ID}"), _Call(
                "DELETE", f"/groups/{b_staff}"
            )
        case "member":
            return _Call("DELETE", f"/groups/{UNKNOWN_GROUP_ID}/members/{UNKNOWN_USER_ID}"), _Call(
                "DELETE", f"/groups/{b_staff}/members/{store.user_id('tenantb.user')}"
            )
    raise LookupError(kind)


@FULL_CORPUS
@pytest.mark.parametrize("kind", ["grant", "key", "group", "member"])
def test_path_id_unknown_or_foreign_is_identical_404(
    client: TestClient, access: AccessFixture, kind: str
) -> None:
    """TENANT-B's grant, key, group and membership look like IDs that name nothing.

    Mutants killed: a 403 for the foreign ID, and a store lookup without its tenant,
    which revokes another tenant's key or lists another tenant's group's dependents.
    """
    unknown, foreign = _path_id_calls(kind, client, access)
    admin = access.headers("acl.admin")
    before = access.store.row_counts()

    unknown_response = unknown.send(client, admin)
    foreign_response = foreign.send(client, admin)

    assert (unknown_response.status_code, foreign_response.status_code) == (404, 404)
    assert envelope(foreign_response) == envelope(unknown_response) == NOT_FOUND
    assert access.store.row_counts() == before
    assert _me_grants(client, access.headers("tenantb.user"))


@pytest.mark.parametrize(
    ("group_name", "member_key"), [("ACL-Admins", "acl.admin"), ("Engineering", "eng.user")]
)
def test_delete_group_in_use_is_409_listing_dependents(
    client: TestClient, access: AccessFixture, group_name: str, member_key: str
) -> None:
    """A group with members or grants, the tenant admin group too, is refused and kept.

    Mutant killed: the delete cascades to the group's grants and memberships, which would
    answer 204 and, for ``ACL-Admins``, leave the tenant without an admin.
    """
    grant_ids = sorted(_grant_ids(client, access, member_key))
    before = access.store.row_counts()

    response = _Call("DELETE", f"/groups/{access.store.group_id(group_name)}").send(
        client, access.headers("acl.admin")
    )

    assert response.status_code == 409, response.text
    assert envelope(response) == {
        "code": "in_use",
        "message": "group is still in use",
        "details": {
            "grant_ids": grant_ids,
            "member_user_ids": [access.store.user_id(member_key)],
            "key_ids": [],
        },
    }
    assert access.store.row_counts() == before


@FULL_CORPUS
def test_revoke_key_is_401_at_once_on_this_replica(
    client: TestClient, access: AccessFixture
) -> None:
    """A revoked key stops on this replica with no clock advance, and a repeat is a no-op.

    ``hr.user``'s context is cached first. Mutant killed: ``forget_key`` not called, which
    would leave the key working from the cache for up to 60 s.
    """
    hr = access.headers("hr.user")
    revoke = _Call("DELETE", f"/keys/{access.store.key_id('hr.user')}")
    warm = client.get("/v1/me", headers=hr)
    audit_before = len(access.store.audit)

    revoked = revoke.send(client, access.headers("acl.admin"))
    after = client.get("/v1/me", headers=hr)
    repeated = revoke.send(client, access.headers("acl.admin"))

    assert (warm.status_code, revoked.status_code, repeated.status_code) == (200, 204, 204)
    assert after.status_code == 401
    assert envelope(after)["code"] == "unauthenticated"
    written = access.store.audit[audit_before:]
    assert [(entry.action, entry.target_id) for entry in written] == [
        (AuditAction.KEY_REVOKED, access.store.key_id("hr.user"))
    ]


def test_remove_member_is_204_then_404_on_repeat(client: TestClient, access: AccessFixture) -> None:
    """A removed membership is gone, so removing it again is the one not-found error.

    Mutant killed: a removal that reports success for a membership that does not exist.
    """
    engineering = access.store.group_id("Engineering")
    user_id = access.store.user_id("eng.user")
    remove = _Call("DELETE", f"/groups/{engineering}/members/{user_id}")
    audit_before = len(access.store.audit)

    first = remove.send(client, access.headers("acl.admin"))
    second = remove.send(client, access.headers("acl.admin"))

    assert first.status_code == 204, first.text
    assert second.status_code == 404
    assert envelope(second) == NOT_FOUND
    written = access.store.audit[audit_before:]
    assert [(entry.action, entry.target_id) for entry in written] == [
        (AuditAction.MEMBER_REMOVED, f"{engineering}:{user_id}")
    ]


@pytest.mark.parametrize("change", ["member", "grant"])
def test_last_tenant_admin_cannot_leave_or_lose_its_grant(
    client: TestClient, access: AccessFixture, change: str
) -> None:
    """``acl.admin`` is the tenant's only admin: its membership and its grant both stay.

    The 409 names the admin group and its members by ID. Mutant killed: the store's
    last-admin check removed, which would answer 204 and leave the tenant with no admin.
    """
    admin = access.headers("acl.admin")
    admin_group = access.store.group_id("ACL-Admins")
    admin_user = access.store.user_id("acl.admin")
    path = (
        f"/groups/{admin_group}/members/{admin_user}"
        if change == "member"
        else f"/grants/{_grant_ids(client, access, 'acl.admin')[0]}"
    )
    before = access.store.row_counts()

    response = _Call("DELETE", path).send(client, admin)

    assert response.status_code == 409, response.text
    assert envelope(response) == {
        "code": "in_use",
        "message": LAST_ADMIN_MESSAGE,
        "details": {"admin_group_ids": [admin_group], "admin_user_ids": [admin_user]},
    }
    assert access.store.row_counts() == before
    assert _grant_ids(client, access, "acl.admin")


def test_last_tenant_admins_key_can_be_revoked(client: TestClient, access: AccessFixture) -> None:
    """A leaked key must stay revocable, even the last admin's own.

    The recovery is ``harborrag auth bootstrap-admin --reissue``, which needs the admin's
    membership, not a live key. Mutant killed: the last-admin check applied to key
    revocation, which would answer 409.
    """
    admin = access.headers("acl.admin")

    revoked = _Call("DELETE", f"/keys/{access.store.key_id('acl.admin')}").send(client, admin)
    after = client.get("/v1/me", headers=admin)

    assert revoked.status_code == 204, revoked.text
    assert after.status_code == 401


_ERROR_REF = {"$ref": "#/components/schemas/Error"}
_EVERY_ADMIN_ERROR = {"401", "403", "503"}
_DOCUMENTED = {
    ("post", "/v1/admin/users"): ("201", True, {"409", "422"}),
    ("get", "/v1/admin/users"): ("200", False, {"422"}),
    ("post", "/v1/admin/groups"): ("201", True, {"409", "422"}),
    ("get", "/v1/admin/groups"): ("200", False, {"422"}),
    ("delete", "/v1/admin/groups/{group_id}"): ("204", False, {"404", "409"}),
    ("post", "/v1/admin/groups/{group_id}/members"): ("201", True, {"404", "409", "422"}),
    ("get", "/v1/admin/groups/{group_id}/members"): ("200", False, {"404", "422"}),
    ("delete", "/v1/admin/groups/{group_id}/members/{user_id}"): ("204", False, {"404", "409"}),
    ("post", "/v1/admin/grants"): ("201", True, {"404", "409", "422"}),
    ("get", "/v1/admin/grants"): ("200", False, {"404", "422"}),
    ("delete", "/v1/admin/grants/{grant_id}"): ("204", False, {"404", "409"}),
    ("post", "/v1/admin/keys"): ("201", True, {"404", "422"}),
    ("get", "/v1/admin/keys"): ("200", False, {"422"}),
    ("delete", "/v1/admin/keys/{key_id}"): ("204", False, {"404"}),
    ("get", "/v1/admin/access/explain"): ("200", False, {"404"}),
}


def test_every_admin_access_route_documents_its_body_and_errors() -> None:
    """Each access route lists its success status, body and errors, all with ``Error``.

    Mutants killed: a route left without its 409 or 422 entry, a 409 documented on a
    route that cannot answer it, a body missing from a POST, an error response on a
    schema other than ``Error``, and ``POST /keys`` without its ``Cache-Control`` header.
    """
    document = create_fastapi_app(ApiSettings()).openapi()

    for (method, path), (success, has_body, errors) in _DOCUMENTED.items():
        operation = document["paths"][path][method]
        responses = operation["responses"]
        wanted = {success} | errors | _EVERY_ADMIN_ERROR
        assert wanted <= set(responses), (method, path, wanted - set(responses))
        assert ("requestBody" in operation) is has_body, (method, path)
        assert ("409" in responses) is ("409" in errors), (method, path)
        for status in wanted - {success}:
            schema = responses[status]["content"]["application/json"]["schema"]
            assert schema == _ERROR_REF, (method, path, status)
    keys_created = document["paths"]["/v1/admin/keys"]["post"]["responses"]["201"]
    assert "Cache-Control" in keys_created["headers"]


def test_documented_table_names_every_access_route() -> None:
    """The table above holds exactly the access routes the app serves.

    Mutant killed: a served access route absent from the table, so its documentation
    goes unchecked.
    """
    served = {
        (method.lower(), route.path)
        for route in api_routes(create_fastapi_app(ApiSettings()).routes)
        if route.name in OPERATIONS and OPERATIONS[route.name].access.action is _ACCESS
        for method in route.methods
    }

    assert served == set(_DOCUMENTED)
