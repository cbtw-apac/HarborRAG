"""Key, tenant and role checks on every route (Story 2 AC6–AC10, AC19)."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from app_test_access import AccessFixture, bearer
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import api_routes
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations.contract import OPERATIONS, RouteClass, TargetCheck
from harborrag_core.config_store import SettingsRegistry
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.domain.member import ROLE_ORDER
from harborrag_core.domain.project import Project
from harborrag_core.security.grants import CallerAccess
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.application.control_plane.settings_service import SettingsService
from harborrag_runtime.testing.connection_fakes import connection_world

pytestmark = pytest.mark.unit

_UNKNOWN_KEY = "hrk_dev_v1_ffffffffffffffffffffffff." + "x" * 43
_PATH_VALUES = {
    "project_id": "demo",
    "connection_id": "demo-tickets",
    "session_id": "session-1",
    "ingestion_id": "ing_1",
    "schedule_id": "demo-hourly",
    "group_id": "grp_" + "0" * 32,
    "user_id": "usr_" + "0" * 32,
    "grant_id": "gnt_" + "0" * 32,
    "key_id": "0" * 24,
}


class _AccessApp(MockAppService):
    """Mock app service with real project and connection services over fakes."""

    def __init__(self) -> None:
        super().__init__()
        self.world = connection_world(
            [
                Project(id="demo", name="DEMO", collection="demo", tenant_id="acme"),
                Project(id="gx1", name="Globex", collection="gx1", tenant_id="globex"),
            ]
        )
        self.connection_service = self.world.service
        self.settings_service = SettingsService(
            control_plane=lambda: self.world.control_plane, registry=SettingsRegistry.default()
        )
        self.project_service = ProjectService(
            control_plane=lambda: self.world.control_plane,
            runs=self.world.service._runs,
            connections=self.world.service,
        )


@pytest.fixture
def service() -> _AccessApp:
    """The app service double the lifespan composes."""
    return _AccessApp()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, service: _AccessApp) -> Iterator[TestClient]:
    """A client of an app whose lifespan composes ``service``."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize(
    "headers",
    [{}, bearer("not-a-key"), bearer(_UNKNOWN_KEY)],
    ids=["missing", "malformed", "unknown-key"],
)
def test_a_missing_or_bad_credential_is_one_plain_401(
    client: TestClient, headers: dict[str, str]
) -> None:
    """A missing, malformed or unknown key gets the same 401 with a Bearer challenge.

    Mutant killed: a status or message that depends on why the key failed, which would
    tell a caller which key IDs exist.
    """
    response = client.get("/v1/admin/connections", headers=headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    error = response.json()["error"]
    assert error["code"] == "unauthenticated"
    assert error["message"] == "missing or invalid credentials"


def _routes(client: TestClient) -> list[tuple[str, str, str]]:
    """Every ``/v1`` route as ``(method, path, operation name)``, with sample path values."""
    routes = []
    for route in api_routes(client.app.routes):  # type: ignore[attr-defined]
        if route.path.startswith("/v1/"):
            assert route.name in OPERATIONS, f"{route.path} has no access classification"
            path = re.sub(r"\{(\w+)\}", lambda match: _PATH_VALUES[match.group(1)], route.path)
            routes.extend((method, path, route.name) for method in sorted(route.methods))
    assert len(routes) >= 20, "the route walk found too few routes to mean anything"
    return routes


@pytest.mark.parametrize(
    ("key_name", "role"),
    [("acme.reader", "reader"), ("acme.ingestor", "editor"), ("acme.admin", "admin")],
)
def test_a_role_below_the_routes_minimum_is_forbidden(
    client: TestClient, service: _AccessApp, access: AccessFixture, key_name: str, role: str
) -> None:
    """Every route the key check guards refuses a role below its minimum and writes nothing.

    A route whose use case checks its target is skipped: the sample body fails validation
    before the use case runs. ``test_api_acl_admin`` sends those routes valid bodies.
    Mutant killed: a route whose registry entry or guard lets a lower role through.
    """

    def state() -> tuple[object, ...]:
        plane = service.world.control_plane
        return (
            dict(plane.projects.projects),  # type: ignore[attr-defined]
            dict(plane.connections.connections),  # type: ignore[attr-defined]
            dict(service.world.secrets.values),
        )

    before = state()
    headers = access.headers(key_name)

    for method, path, name in _routes(client):
        spec = OPERATIONS[name]
        if spec.access.target is TargetCheck.USE_CASE:
            continue
        response = client.request(
            method,
            path,
            headers=headers,
            params={"tenant_id": "acme", "level": "connection:demo/demo-tickets"},
            json={"tenant_id": "acme", "prompt": "hello", "connection_id": "demo-tickets"},
        )
        if spec.access.route_class is RouteClass.CLOSED:
            assert response.status_code == 403, (method, path)
            assert response.json()["error"]["code"] == "closed_under_acl", (method, path)
        elif ROLE_ORDER[role] < ROLE_ORDER[spec.role]:  # type: ignore[index]
            assert response.status_code == 403, (method, path)
            assert response.json()["error"]["code"] == "forbidden", (method, path)
        else:
            assert response.status_code not in {401, 403}, (method, path, response.text)
        if ROLE_ORDER[role] < ROLE_ORDER["editor"]:  # type: ignore[index]
            assert state() == before, (method, path)


def test_every_v1_route_declares_its_minimum_role(client: TestClient) -> None:
    """Each served ``/v1`` route maps to the legacy role level of its registry action.

    Mutant killed: a route registered with a lower action than its role needs.
    """
    roles = {(method, path): OPERATIONS[name].role for method, path, name in _routes(client)}

    assert roles[("GET", "/v1/me")] == "reader"
    assert roles[("GET", "/v1/admin/source-types")] == "editor"
    assert roles[("PUT", "/v1/admin/projects/demo/connections/demo-tickets")] == "editor"
    assert roles[("DELETE", "/v1/admin/projects/demo")] == "admin"
    assert roles[("POST", "/v1/chat/completions")] == "reader"
    assert roles[("GET", "/v1/projects/demo/connections")] == "reader"
    assert roles[("GET", "/v1/admin/settings")] == "editor"
    assert roles[("PATCH", "/v1/admin/settings")] == "admin"
    assert roles[("GET", "/v1/admin/settings/schema")] == "editor"


def test_another_tenants_project_is_not_found(client: TestClient, access: AccessFixture) -> None:
    """A project of another tenant answers 404, as a missing one does.

    Mutant killed: a project lookup without the tenant, or a 403 that confirms the project
    exists.
    """
    response = client.get("/v1/admin/projects/gx1", headers=access.headers("acme.admin"))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/admin/projects"),
        ("GET", "/v1/admin/source-types"),
        ("GET", "/v1/chat/sessions"),
        ("GET", "/v1/admin/ingestions"),
        ("GET", "/v1/me"),
    ],
)
def test_a_tenant_the_credential_does_not_hold_is_refused(
    client: TestClient, access: AccessFixture, method: str, path: str
) -> None:
    """A tenant header the key's grants never reach answers 404 on every route kind.

    Mutant killed: a guard that trusts the tenant header, or answers 403, which confirms
    the tenant exists.
    """
    response = client.request(
        method, path, headers=access.headers("acme.admin", **{"X-Tenant-Id": "globex"})
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_an_api_key_is_a_reader_in_its_tenant(
    client: TestClient, access: AccessFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A reader key reads ``/v1/me``, is refused an ingestor route, and is never echoed.

    Mutants killed: a key given a higher role than its grants, and the raw key in a
    response or a log line. A failure prints no key.
    """
    with caplog.at_level("DEBUG"):
        me = client.get("/v1/me", headers=access.headers("acme.reader"))
        editor_route = client.get("/v1/admin/connections", headers=access.headers("acme.reader"))

    assert me.status_code == 200
    assert (me.json()["tenant_id"], me.json()["role"]) == ("acme", "reader")
    assert editor_route.status_code == 403
    leaked = access.keys["acme.reader"] in me.text + editor_route.text + caplog.text
    assert leaked is False


def test_an_unreachable_key_store_is_unavailable_not_unauthenticated(
    client: TestClient, access: AccessFixture
) -> None:
    """A permission store that cannot be read answers 503, never 401.

    Mutant killed: an unreadable store answered as a bad key (401) or as a caller with no
    grants.
    """
    access.store.fail = True

    response = client.get("/v1/me", headers=access.headers("acme.reader"))

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"


class _ForbiddingKeys:
    """An access service that answers every key with a forbidden refusal."""

    async def context_for_key(self, raw_key: str) -> CallerAccess:
        del raw_key
        raise HarborAuthError("forbidden", forbidden=True)


def test_a_forbidden_answer_from_the_key_lookup_stays_a_403(
    client: TestClient, access: AccessFixture
) -> None:
    """Kills a key check that turns every refusal of the key lookup into a 401."""
    client.app.state.access_service = _ForbiddingKeys()  # type: ignore[attr-defined]

    response = client.get("/v1/me", headers=access.headers("acme.reader"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
