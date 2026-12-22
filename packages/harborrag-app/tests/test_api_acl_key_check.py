"""One key check on every ``/v1`` route: identity only from the key, and the decision order.

Apps come from ``create_fastapi_app`` with the canary corpus's keys. "Envelope" means the
error body without its trace ID. Each security test names the mutant it kills.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from app_test_access import (
    FORBIDDEN,
    NOT_FOUND,
    AccessFixture,
    access_fixture,
    envelope,
    tenant_roles_corpus,
)
from app_test_fixtures import MockAppService
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import api_routes, authorize_request
from harborrag_app.api.settings import (
    REMOVED_AUTH_VARIABLES,
    ApiSettings,
    reject_removed_auth_settings,
)
from harborrag_app.operations.contract import (
    OPERATIONS,
    OperationSpec,
    RouteAccess,
    RouteClass,
    TargetCheck,
)
from harborrag_app.operations.errors import INTERNAL_MESSAGE
from harborrag_app.operations.principal import Principal, principal_for
from harborrag_app.operations.schemas.common import RouteQuery
from harborrag_app.operations.scope import Scope
from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.domain.project import Project
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.schemas.ids import (
    ApiKeyId,
    ProjectId,
    TenantId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_rules import Action
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import PROJECT_A, TENANT_A, TENANT_B
from harborrag_core.security.grants import (
    Caller,
    CallerAccess,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
)
from harborrag_engine.security.access_admin_inputs import TENANT_ID_MESSAGE
from harborrag_engine.security.access_service import AccessService
from harborrag_runtime.application.control_plane.connection_models import ConnectionRuns
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = [pytest.mark.unit, pytest.mark.acl]

UNAUTHENTICATED = {
    "code": "unauthenticated",
    "message": "missing or invalid credentials",
    "details": None,
}
ADMIN_ROUTES = sorted(
    name
    for name, spec in OPERATIONS.items()
    if spec.access.route_class is RouteClass.ADMIN and spec.access.target is TargetCheck.TENANT
)
"""Admin routes the key check refuses a reader on; the use case checks the ``USE_CASE`` ones.

``test_api_acl_admin`` sends a reader's key, with a valid body, to every access route.
"""
QUERY_MODEL_ROUTES = (
    "list_schedules",
    "list_ingestions",
    "list_ingestion_documents",
    "list_failures",
)
"""Routes whose query parameters are one strict model."""
QUERY_MODEL_FILTERS = {
    "/v1/admin/schedules": [
        ("project_id", "query"),
        ("connection_ref", "query"),
        ("operation", "query"),
        ("state", "query"),
        ("due_before", "query"),
        ("cursor", "query"),
        ("limit", "query"),
    ],
    "/v1/admin/ingestions": [
        ("project_id", "query"),
        ("connection_ref", "query"),
        ("status", "query"),
        ("trigger", "query"),
        ("schedule_id", "query"),
        ("created_after", "query"),
        ("cursor", "query"),
        ("limit", "query"),
    ],
    "/v1/admin/ingestions/{ingestion_id}/documents": [
        ("ingestion_id", "path"),
        ("status", "query"),
        ("cursor", "query"),
        ("limit", "query"),
    ],
    "/v1/admin/failures": [
        ("project_id", "query"),
        ("connection_ref", "query"),
        ("stage", "query"),
        ("error_category", "query"),
        ("resolved", "query"),
        ("q", "query"),
        ("cursor", "query"),
        ("limit", "query"),
        ("include_total", "query"),
    ],
}
"""Each route's documented parameters before the key check, tenant parameters aside."""
TENANT_PARAMETERS = [("tenant_id", "query"), ("X-Tenant-Id", "header")]
CONNECTION = "canary-tickets"
PATH_VALUES = {"project_id": PROJECT_A, "connection_id": CONNECTION}
JIRA_CONNECTION = {
    "source_type": "jira",
    "name": "Canary tickets",
    "credentials": {
        "base_url": "https://jira.example.com",
        "email": "bot@example.com",
        "api_token": "canary-token-0000",
    },
    "config": {"jql": "project = CANARY"},
}
OLD_TOKEN_SECRET = b"old-hs256-secret-at-least-32-bytes-long"


@pytest.fixture
def access() -> AccessFixture:
    """The canary corpus's keys instead of the conftest's tenant role keys."""
    return access_fixture()


class _EmptyFailureInbox:
    """A failure inbox that holds no failure."""

    async def page(self, **query: object) -> dict[str, object]:
        """Return an empty page, whatever the filters."""
        del query
        return {"items": [], "next_cursor": None, "counts": {}, "total": 0}


class _AccessApp(MockAppService):
    """The app service double with real connection and project services over fakes."""

    def __init__(self, world: ConnectionWorld) -> None:
        super().__init__()
        self.world = world
        self.connection_service = world.service
        self.ingestion_operations = world.operations
        self.failure_inbox = _EmptyFailureInbox()

        async def provide_runs() -> ConnectionRuns:
            return world.runs

        self.project_service = ProjectService(
            control_plane=lambda: world.control_plane,
            runs=provide_runs,
            connections=world.service,
        )


@pytest.fixture
def world() -> ConnectionWorld:
    """Connection services over fakes, with one canary project and one acme project."""
    return connection_world(
        [
            Project(id=PROJECT_A, name="Project A", collection="canary_a", tenant_id=TENANT_A),
            Project(id="demo", name="Demo", collection="demo", tenant_id="acme"),
        ]
    )


@pytest.fixture
def app_service(world: ConnectionWorld) -> _AccessApp:
    """The app service double the lifespan composes."""
    return _AccessApp(world)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, app_service: _AccessApp) -> FastAPI:
    """An app whose lifespan composes ``app_service`` and the fixture's access service."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (app_service, "test"))
    return create_fastapi_app(ApiSettings())


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client of ``app`` with its lifespan running."""
    with TestClient(app) as test_client:
        yield test_client


def _route(app: FastAPI, name: str) -> tuple[str, str]:
    """Return the method and a concrete path of the route called ``name``."""
    for route in api_routes(app.routes):
        if route.name == name:
            path = re.sub(r"\{(\w+)\}", lambda m: PATH_VALUES.get(m.group(1), "x"), route.path)
            return sorted(route.methods)[0], path
    raise LookupError(name)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _old_jwt() -> str:
    """Build an HS256 token in the shape the removed JWT mode accepted."""
    now = int(time.time())
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    claims = {
        "sub": "u_alex",
        "role": "owner",
        "tenants": [TENANT_A],
        "iat": now,
        "exp": now + 300,
        "iss": "harborrag",
        "aud": "harborrag-api",
    }
    signing_input = f"{header}.{_b64(json.dumps(claims).encode())}"
    signature = hmac.new(OLD_TOKEN_SECRET, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


def _bad_credential(case: str, access: AccessFixture) -> dict[str, str]:
    """Return the headers of one kind of bad credential, changing the store when it needs to."""
    raw = access.keys["hr.user"]
    key_part = raw.partition(".")[0]
    match case:
        case "missing":
            return {}
        case "malformed":
            return {"Authorization": "Bearer hrk_dev_v1_not-a-key"}
        case "unknown":
            return {"Authorization": f"Bearer {generate_key('dev').raw_key}"}
        case "wrong_secret":
            return {"Authorization": f"Bearer {key_part}.{'A' * 43}"}
        case "expired":
            access.store.set_key_expiry("hr.user", utc_now() - timedelta(seconds=1))
            return access.headers("hr.user")
        case "revoked":
            access.store.revoke_key("hr.user", utc_now())
            return access.headers("hr.user")
        case "other_environment":
            return {"Authorization": f"Bearer {raw.replace('hrk_dev_', 'hrk_prod_', 1)}"}
        case "jwt":
            return {"Authorization": f"Bearer {_old_jwt()}"}
    raise ValueError(case)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "malformed",
        "unknown",
        "wrong_secret",
        "expired",
        "revoked",
        "other_environment",
        "jwt",
    ],
)
def test_bypass_bad_expired_revoked_key_is_identical_401(
    client: TestClient, access: AccessFixture, case: str
) -> None:
    """Every bad credential gets one identical 401.

    Kills a different message on the missing-key path, a JWT still accepted, and the
    revoked or expired check removed.
    """
    response = client.get("/v1/me", headers=_bad_credential(case, access))

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == 'Bearer realm="harborrag"'
    assert envelope(response) == UNAUTHENTICATED


@pytest.mark.parametrize(
    "source", ["query_api_key", "x_api_key_header", "basic_scheme", "lowercase_token_param"]
)
def test_key_outside_the_bearer_header_is_401(
    client: TestClient, access: AccessFixture, source: str
) -> None:
    """Kills a second credential source next to the ``Authorization: Bearer`` header."""
    raw = access.keys["acl.admin"]
    requests = {
        "query_api_key": {"params": {"api_key": raw}},
        "x_api_key_header": {"headers": {"X-API-Key": raw}},
        "basic_scheme": {"headers": {"Authorization": f"Basic {raw}"}},
        "lowercase_token_param": {"params": {"token": raw}},
    }

    response = client.get("/v1/me", **requests[source])

    assert response.status_code == 401
    assert envelope(response) == UNAUTHENTICATED


def test_revoked_key_stops_after_the_cache_ttl(client: TestClient, access: AccessFixture) -> None:
    """Kills a context cache with no time to live."""
    first = client.get("/v1/me", headers=access.headers("hr.user"))
    access.store.revoke_key("hr.user", utc_now())
    access.monotonic.advance(59)
    cached = client.get("/v1/me", headers=access.headers("hr.user"))
    access.monotonic.advance(2)
    stopped = client.get("/v1/me", headers=access.headers("hr.user"))

    assert (first.status_code, cached.status_code, stopped.status_code) == (200, 200, 401)
    assert envelope(stopped) == UNAUTHENTICATED


def test_admin_key_revoked_in_the_store_stops_at_once_on_access_routes_only(
    client: TestClient, access: AccessFixture
) -> None:
    """An access route reloads the key; every other admin route answers from the cache.

    The store revokes ``acl.admin`` with no ``forget_key`` and no clock advance, so its
    context is still cached. Mutants killed: the access admin service trusting the cached
    context instead of reloading the key, which would answer ``201`` and write a group.
    The other route's ``200`` pins the cache window the docs promise for it.
    """
    admin = access.headers("acl.admin")
    warm = client.get("/v1/admin/projects", headers=admin)
    rows_before = access.store.row_counts()
    access.store.revoke_key("acl.admin", utc_now())

    access_route = client.post("/v1/admin/groups", json={"name": "New-Group"}, headers=admin)
    other_route = client.get("/v1/admin/projects", headers=admin)

    assert (warm.status_code, other_route.status_code) == (200, 200)
    assert access_route.status_code == 401
    assert envelope(access_route) == UNAUTHENTICATED
    assert access.store.row_counts() == rows_before


def test_key_name_the_engine_refuses_is_422_without_the_submitted_value(
    client: TestClient, access: AccessFixture
) -> None:
    """A bad key name is a 422 that names the field, not the value.

    Mutant killed: a 422 body that repeats the submitted name.
    """
    owner = access.store.user_id("hr.user")
    body = {"user_id": owner, "name": "Sentinel-7f3a_Name", "expires_in_days": 1}

    response = client.post("/v1/admin/keys", json=body, headers=access.headers("acl.admin"))

    assert response.status_code == 422, response.text
    details = response.json()["error"]["details"]
    assert [issue["field"] for issue in details] == ["name"]
    assert "sentinel-7f3a" not in response.text.lower()


def test_bypass_forged_tenant_query_is_not_found(client: TestClient, access: AccessFixture) -> None:
    """A tenant named in the query that the key does not reach is not found.

    Kills the query parameter ignored (200), the old ``403 tenant_forbidden``, and a lookup
    of the foreign tenant.
    """
    response = client.get(
        "/v1/me", params={"tenant_id": TENANT_B}, headers=access.headers("hr.user")
    )

    assert response.status_code == 404
    assert envelope(response) == NOT_FOUND
    assert "TENANT-B" not in response.text
    assert access.store.calls == Counter({"load_key": 1})


def test_bypass_forged_tenant_header_is_not_found(
    client: TestClient, access: AccessFixture
) -> None:
    """A tenant named in ``X-Tenant-Id`` that the key does not reach is not found.

    Kills the header ignored (200), the old ``403 tenant_forbidden``, and a lookup of the
    foreign tenant.
    """
    by_header = client.get("/v1/me", headers=access.headers("hr.user", **{"X-Tenant-Id": TENANT_B}))
    by_query = client.get(
        "/v1/me", params={"tenant_id": TENANT_B}, headers=access.headers("hr.user")
    )

    assert (by_header.status_code, by_query.status_code) == (404, 404)
    assert envelope(by_header) == envelope(by_query) == NOT_FOUND
    assert "TENANT-B" not in by_header.text
    assert access.store.calls == Counter({"load_key": 1})


def test_own_tenant_named_explicitly_is_allowed(client: TestClient, access: AccessFixture) -> None:
    """Kills a guard that refuses any named tenant, the caller's own included."""
    response = client.get("/v1/me", headers=access.headers("hr.user", **{"X-Tenant-Id": TENANT_A}))

    assert response.status_code == 200
    assert response.json()["tenant_id"] == TENANT_A


def test_tenant_header_and_query_must_agree(client: TestClient, access: AccessFixture) -> None:
    """Kills one of the two tenant sources silently winning over the other."""
    response = client.get(
        "/v1/me",
        params={"tenant_id": TENANT_B},
        headers=access.headers("hr.user", **{"X-Tenant-Id": TENANT_A}),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["details"][0]["field"] == "tenant_id"


@pytest.mark.parametrize("route", QUERY_MODEL_ROUTES)
def test_tenant_query_reaches_routes_with_a_query_model(
    app: FastAPI, client: TestClient, access: AccessFixture, route: str
) -> None:
    """``?tenant_id`` names the tenant on a route whose query is a strict model, too.

    Kills the key check's ``tenant_id`` refused by the route's query model as an extra
    field (422), and the model widened to ignore unknown fields, which lets a typo pass.
    """
    method, path = _route(app, route)
    headers = access.headers("acl.admin")

    plain = client.request(method, path, headers=headers)
    named = client.request(method, path, params={"tenant_id": TENANT_A}, headers=headers)
    typo = client.request(method, path, params={"tenant_idd": TENANT_A}, headers=headers)

    assert named.status_code == plain.status_code != 422
    assert typo.status_code == 422


@pytest.mark.parametrize(("path", "filters"), list(QUERY_MODEL_FILTERS.items()))
def test_query_model_routes_document_their_filters_one_by_one(
    app: FastAPI, path: str, filters: list[tuple[str, str]]
) -> None:
    """A route whose query is one model documents each filter as before the key check.

    Kills the guard's ``tenant_id`` declared as a query parameter of its own, which makes
    FastAPI document the model as one required ``query`` object and drop every filter.
    """
    parameters = app.openapi()["paths"][path]["get"]["parameters"]
    documented = [(parameter["name"], parameter["in"]) for parameter in parameters]

    assert [entry for entry in documented if entry not in TENANT_PARAMETERS] == filters
    assert [entry for entry in documented if entry in TENANT_PARAMETERS] == TENANT_PARAMETERS


def test_every_v1_operation_documents_the_tenant_once(app: FastAPI) -> None:
    """Kills the tenant query parameter left undocumented, or documented twice."""
    paths = app.openapi()["paths"]
    operations = [
        operation
        for path, methods in paths.items()
        if path.startswith("/v1/")
        for operation in methods.values()
    ]

    assert operations
    for operation in operations:
        names = [(parameter["name"], parameter["in"]) for parameter in operation["parameters"]]
        assert [entry for entry in names if entry in TENANT_PARAMETERS] == TENANT_PARAMETERS


@pytest.mark.parametrize(
    ("params", "headers", "expected"),
    [
        pytest.param(
            {"tenant_id": "T" * 129},
            {},
            ("tenant_id is longer than 128 characters", "tenant_id"),
            id="over-long-query",
        ),
        pytest.param(
            {"tenant_id": f"{TENANT_B}\x00"},
            {},
            (TENANT_ID_CHARACTER_MESSAGE, "tenant_id"),
            id="nul-in-query",
        ),
        pytest.param(
            {},
            {"X-Tenant-Id": "\x00"},
            (TENANT_ID_CHARACTER_MESSAGE, "X-Tenant-Id"),
            id="nul-in-header",
        ),
        pytest.param(
            {"tenant_id": f"{TENANT_B}\x7f"},
            {"X-Tenant-Id": f"{TENANT_B}\x7f"},
            (TENANT_ID_CHARACTER_MESSAGE, "X-Tenant-Id"),
            id="delete-in-both",
        ),
        pytest.param(
            {"tenant_id": "T" * 129 + "\x00"},
            {},
            (TENANT_ID_CHARACTER_MESSAGE, "tenant_id"),
            id="over-long-with-nul",
        ),
        pytest.param(
            {},
            {"X-Tenant-Id": "T" * 129},
            ("X-Tenant-Id is longer than 128 characters", "X-Tenant-Id"),
            id="over-long-header",
        ),
        pytest.param(
            {},
            {"X-Tenant-Id": "T" * 129 + "\x00"},
            (TENANT_ID_CHARACTER_MESSAGE, "X-Tenant-Id"),
            id="over-long-header-with-nul",
        ),
        pytest.param(
            {"tenant_id": f"{TENANT_B}\u2028"},
            {},
            (TENANT_ID_CHARACTER_MESSAGE, "tenant_id"),
            id="line-separator-in-query",
        ),
        pytest.param(
            {"tenant_id": f"{TENANT_B}\u200b"},
            {},
            (TENANT_ID_CHARACTER_MESSAGE, "tenant_id"),
            id="zero-width-space-in-query",
        ),
        pytest.param(
            {}, {"X-Tenant-Id": "acme corp"}, (TENANT_ID_MESSAGE, "X-Tenant-Id"), id="space-header"
        ),
        pytest.param(
            {}, {"X-Tenant-Id": "*"}, (TENANT_ID_MESSAGE, "X-Tenant-Id"), id="star-header"
        ),
        pytest.param(
            {"tenant_id": "-acme"}, {}, (TENANT_ID_MESSAGE, "tenant_id"), id="leading-dash-query"
        ),
        pytest.param(
            {"tenant_id": "acme corp"},
            {"X-Tenant-Id": "acme corp"},
            (TENANT_ID_MESSAGE, "X-Tenant-Id"),
            id="space-in-both",
        ),
    ],
)
def test_malformed_tenant_is_refused_before_the_access_check(
    client: TestClient,
    access: AccessFixture,
    params: dict[str, str],
    headers: dict[str, str],
    expected: tuple[str, str],
) -> None:
    """A tenant ID that breaks the rule answers 422 unread, naming the field that carried it.

    The key reaches every tenant, so a malformed tenant that got through would be looked
    up in the permission store, where PostgreSQL cannot hold a NUL.

    Mutants killed: the 128-character limit lost when the query parameter left the
    signature; a control character, NUL included, passed on as a tenant, which gave 404
    here and an outage on PostgreSQL; format characters and line separators passed on;
    the header's length checked before its characters, which answers a NUL with the
    length text; a malformed header reported as the query parameter the caller never sent.
    """
    access.store.seed_grant(
        Grant(
            new_grant_id(),
            access.store.group_id("Engineering"),
            ResourceRef(TenantId(TENANT_A), all_tenants=True),
            GrantRole.READER,
        )
    )

    response = client.get("/v1/me", params=params, headers=access.headers("eng.user", **headers))

    error = response.json()["error"]
    assert response.status_code == 422
    assert (error["message"], error["details"][0]["field"]) == expected
    assert access.store.calls["locate"] == 0


@pytest.mark.parametrize("case", ["missing", "wrong_secret"])
@pytest.mark.parametrize(
    ("params", "headers"),
    [
        pytest.param({"tenant_id": TENANT_B}, {"X-Tenant-Id": TENANT_A}, id="disagreeing"),
        pytest.param({"tenant_id": "T" * 129}, {}, id="long_query"),
        pytest.param({}, {"X-Tenant-Id": "T" * 129}, id="long_header"),
        pytest.param({}, {"X-Tenant-Id": "acme corp"}, id="malformed_header"),
    ],
)
def test_bad_key_is_401_before_the_tenant_is_read(
    client: TestClient,
    access: AccessFixture,
    case: str,
    params: dict[str, str],
    headers: dict[str, str],
) -> None:
    """Kills the tenant validated before the key, which answers a caller without one 422."""
    response = client.get(
        "/v1/me", params=params, headers={**_bad_credential(case, access), **headers}
    )

    assert response.status_code == 401
    assert envelope(response) == UNAUTHENTICATED


def test_over_long_tenant_header_is_refused(client: TestClient, access: AccessFixture) -> None:
    """Kills the header's 128-character limit lost when the key check moved before it."""
    response = client.get("/v1/me", headers=access.headers("hr.user", **{"X-Tenant-Id": "T" * 129}))

    assert response.status_code == 422


def test_route_query_subclass_may_not_declare_tenant_id() -> None:
    """Kills a route query model whose own ``tenant_id`` field the key check would empty."""
    with pytest.raises(TypeError, match="tenant_id"):

        class _ClashingQuery(RouteQuery):
            tenant_id: str | None = None


def test_bypass_identity_in_request_fields_is_ignored(
    client: TestClient, access: AccessFixture
) -> None:
    """Kills a guard that reads the caller's identity from the request instead of the key."""
    other_user = str(access.store.user_id("eng.user"))
    admin_group = str(access.store.group_id("ACL-Admins"))
    response = client.get(
        "/v1/me",
        params={"user_id": other_user, "group_id": admin_group, "principal_id": "user:x"},
        headers=access.headers(
            "hr.user",
            **{
                "X-User-Id": other_user,
                "X-Group-Id": admin_group,
                "X-Principal-Id": f"user:{other_user}",
            },
        ),
    )

    body = response.json()
    assert response.status_code == 200
    assert body["principal_id"] == f"user:{access.store.user_id('hr.user')}"
    assert (body["tenant_id"], body["role"]) == (TENANT_A, "reader")


def _state(world: ConnectionWorld) -> tuple[object, ...]:
    """Return copies of everything an admin route could write."""
    control_plane = world.control_plane
    return (
        dict(control_plane.projects.projects),  # type: ignore[attr-defined]  # the fake's dict
        dict(control_plane.connections.connections),  # type: ignore[attr-defined]  # the fake's dict
        dict(world.secrets.values),
        list(world.submitter.commands),
    )


@pytest.mark.parametrize("route", ADMIN_ROUTES)
def test_bypass_reader_key_on_admin_route_is_forbidden_nothing_written(
    app: FastAPI, client: TestClient, world: ConnectionWorld, access: AccessFixture, route: str
) -> None:
    """A reader's key on an admin route is refused by the guard and writes nothing.

    Kills the guard skipping ``check_request``: the operation's own role check would
    still answer 403, but with its own message.
    """
    seeded = client.put(
        f"/v1/admin/projects/{PROJECT_A}/connections/{CONNECTION}",
        json=JIRA_CONNECTION,
        headers=access.headers("acl.admin"),
    )
    assert seeded.status_code == 201
    before = _state(world)
    method, path = _route(app, route)

    response = client.request(method, path, headers=access.headers("eng.user"))

    assert response.status_code == 403
    assert envelope(response) == FORBIDDEN
    assert _state(world) == before


def test_no_group_key_on_admin_route_is_not_found(
    client: TestClient, access: AccessFixture
) -> None:
    """Kills the guard skipping ``check_request``: the caller reaches nothing, so 404."""
    response = client.get("/v1/admin/connections", headers=access.headers("nogroup.user"))

    assert response.status_code == 404
    assert envelope(response) == NOT_FOUND


class TestTenantRoleKeys:
    """Keys whose groups hold one role on the whole tenant."""

    @pytest.fixture
    def access(self) -> AccessFixture:
        """The conftest's tenant role keys instead of this module's canary keys."""
        return access_fixture(tenant_roles_corpus())

    def test_tenant_admin_key_reaches_admin_routes(
        self, client: TestClient, access: AccessFixture
    ) -> None:
        """Kills a guard that refuses everything."""
        projects = client.get("/v1/admin/projects", headers=access.headers("acme.admin"))
        connections = client.get("/v1/admin/connections", headers=access.headers("acme.ingestor"))
        settings = client.patch(
            "/v1/admin/settings", json={}, headers=access.headers("acme.ingestor")
        )

        assert projects.status_code == 200
        assert [item["project_id"] for item in projects.json()["items"]] == ["demo"]
        assert connections.status_code == 200
        assert settings.status_code == 403
        assert envelope(settings) == FORBIDDEN


def test_bypass_permission_store_down_is_503_no_results(
    client: TestClient, access: AccessFixture
) -> None:
    """Kills an unreadable store answered as 401 or treated as a caller with no grants."""
    access.store.fail = True
    down = client.get("/v1/me", headers=access.headers("hr.user"))
    access.store.fail = False
    up = client.get("/v1/me", headers=access.headers("hr.user"))

    assert down.status_code == 503
    assert down.json()["error"]["code"] == "dependency_unavailable"
    assert "grants" not in down.text
    assert "principal" not in down.text
    assert up.status_code == 200


def test_unclassified_v1_route_fails_closed(app: FastAPI, access: AccessFixture) -> None:
    """Kills a guard that lets a route name missing from the registry through."""
    ran: list[bool] = []
    router = APIRouter(prefix="/v1", dependencies=[Depends(authorize_request)])

    @router.get("/unlisted", name="unlisted")
    async def unlisted() -> dict[str, bool]:
        ran.append(True)
        return {"ok": True}

    app.include_router(router)
    with TestClient(app) as test_client:
        response = test_client.get("/v1/unlisted", headers=access.headers("acl.admin"))

    assert response.status_code == 500
    assert envelope(response) == {
        "code": "internal_error",
        "message": INTERNAL_MESSAGE,
        "details": None,
    }
    assert ran == []


def test_use_case_target_resolves_only_the_tenant(
    app: FastAPI, access: AccessFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills the target ignored: the guard would check the admin action and answer 403."""
    monkeypatch.setitem(
        OPERATIONS,  # type: ignore[arg-type]  # the registry is a dict behind a Mapping type
        "use_case_probe",
        OperationSpec(RouteAccess(RouteClass.ADMIN, Action.MANAGE_SETTINGS, TargetCheck.USE_CASE)),
    )
    router = APIRouter(prefix="/v1", dependencies=[Depends(authorize_request)])

    @router.get("/use-case-probe", name="use_case_probe")
    async def use_case_probe() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(router)
    with TestClient(app) as test_client:
        response = test_client.get("/v1/use-case-probe", headers=access.headers("eng.user"))

    assert response.status_code == 200


def _grant(role: GrantRole, target: ResourceRef) -> Grant:
    return Grant(new_grant_id(), new_group_id(), target, role)


_TENANT = ResourceRef(TenantId(TENANT_A))
_PROJECT = ResourceRef(TenantId(TENANT_A), ProjectId(PROJECT_A))
_OTHER_TENANT = ResourceRef(TenantId(TENANT_B))


def _caller_access(caller: Caller, grants: tuple[Grant, ...]) -> CallerAccess:
    return CallerAccess(
        caller=caller,
        key_id=ApiKeyId("0" * 24),
        group_ids=frozenset(grant.group_id for grant in grants),
        grants=grants,
        key_expires_at=utc_now() + timedelta(days=1),
    )


@pytest.mark.parametrize(
    ("grants", "role"),
    [
        pytest.param(
            (_grant(GrantRole.ADMIN, _PROJECT), _grant(GrantRole.READER, _TENANT)),
            "reader",
            id="project_admin_plus_tenant_reader",
        ),
        pytest.param((_grant(GrantRole.INGESTOR, _TENANT),), "editor", id="tenant_ingestor"),
        pytest.param((_grant(GrantRole.ADMIN, _TENANT),), "admin", id="tenant_admin"),
        pytest.param((), "reader", id="none"),
        pytest.param((_grant(GrantRole.ADMIN, _OTHER_TENANT),), "reader", id="other_tenant_admin"),
    ],
)
def test_principal_role_counts_only_tenant_wide_grants(
    grants: tuple[Grant, ...], role: str
) -> None:
    """Kills the highest role taken over every grant instead of the tenant-wide ones."""
    caller = Caller(CallerKind.USER, new_user_id(), TenantId(TENANT_A))

    principal = principal_for(_caller_access(caller, grants), TenantId(TENANT_A))

    assert principal.role == role
    assert principal.subject == caller.principal_id
    assert principal.user_id == str(caller.id)
    assert principal.tenant_ids == frozenset({TENANT_A})
    assert principal.token_kind == "api_key"


def test_principal_defaults_to_an_api_key_credential() -> None:
    """Kills the default left at the removed ``jwt``, which records a key's caller as a user."""
    principal = Principal("user:usr_default", "reader", frozenset({TENANT_A}))

    assert (principal.token_kind, principal.kind) == ("api_key", "api_key")


@pytest.mark.parametrize("user_id", ["", "   "], ids=["empty", "spaces"])
def test_principal_refuses_a_blank_user_id(user_id: str) -> None:
    """Kills the blank-user check removed, which would key sessions to an empty owner."""
    with pytest.raises(ValueError, match="must not be blank"):
        Principal("user:usr_blank", "reader", frozenset({TENANT_A}), user_id=user_id)


def test_principal_for_service_key_acts_as_its_group() -> None:
    """Kills a service key's user ID taken from the bare group ID, which a user ID could match."""
    group_id = new_group_id()
    caller = Caller(CallerKind.SERVICE, group_id, TenantId(TENANT_A))

    principal = principal_for(_caller_access(caller, ()), TenantId(TENANT_A))

    assert principal.subject == principal.user_id == f"group:{group_id}"


def test_principal_for_a_moved_key_acts_as_its_old_owner() -> None:
    """Kills a moved key's sessions keyed by its new group, where its holder cannot reach them.

    The subject stays the group, which the rate limit counts by.
    """
    group_id = new_group_id()
    caller = Caller(CallerKind.SERVICE, group_id, TenantId(TENANT_A))
    access = replace(_caller_access(caller, ()), legacy_owner="user-alex")

    principal = principal_for(access, TenantId(TENANT_A))

    assert principal.user_id == "user-alex"
    assert principal.subject == f"group:{group_id}"


@pytest.mark.parametrize(
    ("kind", "actor_type"),
    [(CallerKind.USER, "user"), (CallerKind.SERVICE, "api_key")],
)
def test_scope_records_a_personal_key_as_a_user_and_a_service_key_as_a_key(
    kind: CallerKind, actor_type: str
) -> None:
    """A run started with a personal key is triggered by a user; with a service key, by a key.

    Kills the mutant: every HTTP caller recorded as ``api_key``, so ``?trigger=user`` misses
    the runs people start with their own keys.
    """
    caller_id = new_user_id() if kind is CallerKind.USER else new_group_id()
    access = _caller_access(Caller(kind, caller_id, TenantId(TENANT_A)), ())

    scope = Scope(principal_for(access, TenantId(TENANT_A)), TENANT_A, access=access)

    assert scope.actor_type == actor_type
    assert scope.actor == access.caller.principal_id


@pytest.mark.parametrize("name", ["HARBORRAG_AUTH_MODE", "HARBORRAG_AUTH_SECRET"])
def test_removed_auth_settings_refuse_start(name: str) -> None:
    """Kills the removed setting silently ignored."""
    with pytest.raises(HarborConfigurationError) as raised:
        reject_removed_auth_settings({name: "none"})

    assert name in REMOVED_AUTH_VARIABLES
    assert name in str(raised.value)
    reject_removed_auth_settings({name: ""})


def test_removed_auth_setting_message_never_holds_its_value() -> None:
    """Kills a refusal that echoes the old signing secret."""
    secret = "sentinel-signing-secret-0123456789abcdef"

    with pytest.raises(HarborConfigurationError) as raised:
        reject_removed_auth_settings({"HARBORRAG_AUTH_SECRET": secret})

    assert secret not in str(raised.value)


def test_mcp_auth_mode_is_not_a_removed_setting() -> None:
    """Kills a refusal that matches the MCP server's own ``HARBORRAG_MCP_AUTH_MODE``."""
    reject_removed_auth_settings({"HARBORRAG_MCP_AUTH_MODE": "api_key"})


def test_app_factory_refuses_a_removed_auth_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kills the factory not calling ``reject_removed_auth_settings``."""
    monkeypatch.setenv("HARBORRAG_AUTH_MODE", "none")

    with pytest.raises(HarborConfigurationError, match="HARBORRAG_AUTH_MODE"):
        create_fastapi_app(ApiSettings())


def test_raw_key_never_logged(
    client: TestClient, access: AccessFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Kills a rejection log line that carries the presented key or its secret."""
    caplog.set_level(logging.DEBUG)
    access.store.revoke_key("eng.user", utc_now())

    rejected = client.get("/v1/me", headers=access.headers("eng.user"))
    accepted = client.get("/v1/me", headers=access.headers("hr.user"))

    assert (rejected.status_code, accepted.status_code) == (401, 200)
    assert "api.key_rejected" in caplog.text
    for name in ("eng.user", "hr.user"):
        raw = access.keys[name]
        assert raw not in caplog.text
        assert raw.partition(".")[2] not in caplog.text


@dataclass
class _RecordingResources:
    """Access resources that record closing and can refuse to start."""

    service: AccessService
    refuse: bool = False
    closed: bool = False

    async def start(self) -> None:
        if self.refuse:
            raise HarborConfigurationError("HARBORRAG_ACCESS_DB_URL names a login that can write")

    async def aclose(self) -> None:
        self.closed = True


def test_lifespan_refuses_to_start_when_the_access_login_is_refused(
    app: FastAPI, access: AccessFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills ``start`` never awaited, which skips the access login's write check."""
    resources = _RecordingResources(access.service, refuse=True)
    monkeypatch.setattr(api_app, "select_access_resources", lambda: resources)

    with pytest.raises(HarborConfigurationError), TestClient(app):
        pass

    assert resources.closed


def test_lifespan_serves_with_the_access_service_and_closes_it(
    app: FastAPI, access: AccessFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills the access resources left open at shutdown."""
    resources = _RecordingResources(access.service)
    monkeypatch.setattr(api_app, "select_access_resources", lambda: resources)

    with TestClient(app) as test_client:
        response = test_client.get("/v1/me", headers=access.headers("hr.user"))
        assert app.state.access_service is access.service
        assert not resources.closed

    assert response.status_code == 200
    assert resources.closed
