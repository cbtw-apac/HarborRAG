"""Every route is classified once, with the action it needs, in the shared route registry.

The registry half checks the table itself. The app half checks the built app against it: the
gate that CI runs, and the access the OpenAPI document publishes. Each gate test names the
mutant it kills.
"""

from pathlib import Path

import pytest
from app_test_fixtures import MockAppService
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import authorize_request, route_access_violations
from harborrag_app.api.settings import ApiSettings
from harborrag_app.cli.registry import ACCESS_ADMIN_REASON, HTTP_ONLY
from harborrag_app.operations.contract import (
    LEGACY_ROLE,
    OPERATIONS,
    PUBLIC_ROUTE_PATHS,
    PUBLIC_ROUTES,
    OperationSpec,
    RouteAccess,
    RouteClass,
    TargetCheck,
    protected,
    route_access,
)
from harborrag_core.security.access_rules import Action
from harborrag_core.security.grants import GrantRole

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CHAT_ROUTES = {
    "create_chat_completion",
    "create_chat_session",
    "list_chat_sessions",
    "list_conversation_messages",
}
VIEW_SOURCES_ROUTES = {
    "list_source_types",
    "list_connections",
    "get_connection",
    "read_settings",
    "settings_schema",
}
MANAGE_SETTINGS_ROUTES = {
    "list_projects",
    "get_project",
    "put_project",
    "delete_project",
    "patch_settings",
}
MANAGE_ACCESS_ROUTES = {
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
}
USE_CASE_TARGET_ROUTES = {"create_grant", "list_grants", "revoke_grant", "explain_access"}
READ_DOCUMENT_ROUTES = {"read_evidence"}
PROTECTED_ROUTES = {
    "me",
    "search",
    "list_searchable_connections",
    *CHAT_ROUTES,
    *READ_DOCUMENT_ROUTES,
}
RUN_INGESTION_ROUTES = (
    set(OPERATIONS)
    - VIEW_SOURCES_ROUTES
    - MANAGE_SETTINGS_ROUTES
    - MANAGE_ACCESS_ROUTES
    - PROTECTED_ROUTES
)
ERROR_REF = {"$ref": "#/components/schemas/Error"}
KEY_CHECK_ERRORS = ("401", "403", "404")
TENANT_PARAMETERS = {("tenant_id", "query"), ("X-Tenant-Id", "header")}


def test_every_operation_has_a_class_and_an_action() -> None:
    """Mutant killed: an entry left PROTECTED with a management action, or a class dropped."""
    for name, spec in OPERATIONS.items():
        assert isinstance(spec.access.route_class, RouteClass), name
        assert isinstance(spec.access.action, Action), name
    assert {
        name for name, spec in OPERATIONS.items() if spec.access.route_class is RouteClass.ADMIN
    } == (
        VIEW_SOURCES_ROUTES | MANAGE_SETTINGS_ROUTES | MANAGE_ACCESS_ROUTES | RUN_INGESTION_ROUTES
    )
    assert {
        name for name, spec in OPERATIONS.items() if spec.access.route_class is RouteClass.PROTECTED
    } == PROTECTED_ROUTES
    for name in PROTECTED_ROUTES:
        bucket = "chat" if name == "create_chat_completion" else "default"
        action = Action.READ_DOCUMENT if name in READ_DOCUMENT_ROUTES else Action.SEARCH
        expected = RouteAccess(RouteClass.PROTECTED, action, bucket=bucket)
        assert OPERATIONS[name].access == expected, name


def test_registry_classes_admin_access_routes() -> None:
    """The 15 access routes are ADMIN with MANAGE_ACCESS, outside the port, targets per H7.

    Mutant killed: a grant route that checks the whole tenant (a project admin could not
    grant), a user route left to the use case, or an access route served through the port.
    """
    assert len(MANAGE_ACCESS_ROUTES) == 15
    for name in MANAGE_ACCESS_ROUTES:
        spec = OPERATIONS[name]
        assert spec.access.route_class is RouteClass.ADMIN, name
        assert spec.access.action is Action.MANAGE_ACCESS, name
        assert spec.port is False, name
        expected = TargetCheck.USE_CASE if name in USE_CASE_TARGET_ROUTES else TargetCheck.TENANT
        assert spec.access.target is expected, name
        assert spec.role == "admin", name


def test_access_routes_are_http_only_in_the_cli() -> None:
    """Mutant killed: an access route missing from ``HTTP_ONLY``, which the parity check needs."""
    assert MANAGE_ACCESS_ROUTES <= set(HTTP_ONLY)
    assert {HTTP_ONLY[name] for name in MANAGE_ACCESS_ROUTES} == {ACCESS_ADMIN_REASON}


@pytest.mark.parametrize(
    ("names", "action"),
    [
        (VIEW_SOURCES_ROUTES, Action.VIEW_SOURCES),
        (MANAGE_SETTINGS_ROUTES, Action.MANAGE_SETTINGS),
        (MANAGE_ACCESS_ROUTES, Action.MANAGE_ACCESS),
        (RUN_INGESTION_ROUTES, Action.RUN_INGESTION),
        (CHAT_ROUTES, Action.SEARCH),
        (READ_DOCUMENT_ROUTES, Action.READ_DOCUMENT),
    ],
)
def test_route_actions_follow_the_class_table(names: set[str], action: Action) -> None:
    """Mutant killed: a management route typed with a lower action."""
    assert names
    assert {OPERATIONS[name].access.action for name in names} == {action}


@pytest.mark.parametrize("action", [Action.SEARCH, Action.READ_DOCUMENT])
def test_route_access_rejects_a_reader_action_on_an_admin_route(action: Action) -> None:
    """Mutant killed: a management route typed ``SEARCH``, which any reader would pass."""
    with pytest.raises(ValueError, match="admin"):
        RouteAccess(RouteClass.ADMIN, action)


@pytest.mark.parametrize(
    "action",
    [Action.RUN_INGESTION, Action.VIEW_SOURCES, Action.MANAGE_ACCESS, Action.MANAGE_SETTINGS],
)
def test_route_access_rejects_an_admin_action_on_a_protected_route(action: Action) -> None:
    """Mutant killed: a protected route that needs more than reader."""
    with pytest.raises(ValueError, match="protected"):
        RouteAccess(RouteClass.PROTECTED, action)


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("me", "reader"),
        ("list_connections", "editor"),
        ("put_connection", "editor"),
        ("start_ingestion", "editor"),
        ("read_settings", "editor"),
        ("delete_project", "admin"),
        ("patch_settings", "admin"),
        ("create_chat_completion", "reader"),
        ("search", "reader"),
        ("read_evidence", "reader"),
    ],
)
def test_operation_role_is_the_legacy_level_of_its_action(name: str, role: str) -> None:
    """Mutant killed: ``LEGACY_ROLE[INGESTOR] == "admin"``, so an ingestor fails inside."""
    assert OPERATIONS[name].role == role


def test_legacy_role_maps_each_grant_role() -> None:
    """Mutant killed: a swapped or missing level in the legacy ladder."""
    assert dict(LEGACY_ROLE) == {
        GrantRole.READER: "reader",
        GrantRole.INGESTOR: "editor",
        GrantRole.ADMIN: "admin",
    }


def test_no_operation_is_closed_after_the_acl_reopening() -> None:
    """Every operation is protected or admin, and the registry has no closed class left.

    Message history redacts answers made under other access, and the picker lists only the
    connections the key may read, so no route waits for an access filter any more.

    Mutants killed: an operation in a class that refuses every key; a closed class kept in
    the registry with no route in it.
    """
    assert {route_class.value for route_class in RouteClass} == {"protected", "admin", "public"}
    assert {spec.access.route_class for spec in OPERATIONS.values()} == {
        RouteClass.PROTECTED,
        RouteClass.ADMIN,
    }


def test_chat_completions_sessions_and_history_are_protected_search_routes() -> None:
    """Chat answers, and history redacts, through the key's grants, so any reader may call it.

    Mutant killed: a chat route given a class other than protected.
    """
    assert {OPERATIONS[name].access.route_class for name in CHAT_ROUTES} == {RouteClass.PROTECTED}


def test_chat_completions_charge_the_chat_bucket() -> None:
    """Mutant killed: completions charged to the default bucket."""
    assert OPERATIONS["create_chat_completion"].access.bucket == "chat"
    others = {name for name, spec in OPERATIONS.items() if spec.access.bucket == "chat"}
    assert others == {"create_chat_completion"}


def test_public_routes_are_probes_and_api_docs() -> None:
    """Mutant killed: a route that needs no key slipping into or out of the public set."""
    assert set(PUBLIC_ROUTES) == {
        "healthz",
        "readyz",
        "_redirect_root",
        "openapi",
        "swagger_ui_html",
        "swagger_ui_redirect",
    }
    assert not set(PUBLIC_ROUTES) & set(OPERATIONS)
    assert all(PUBLIC_ROUTES.values())


def test_public_routes_are_pinned_to_their_paths() -> None:
    """Mutant killed: a public route without a pinned path, or a pin moved to another path."""
    assert dict(PUBLIC_ROUTE_PATHS) == {
        "healthz": "/healthz",
        "readyz": "/readyz",
        "_redirect_root": "/",
        "openapi": "/openapi.json",
        "swagger_ui_html": "/docs",
        "swagger_ui_redirect": "/docs/oauth2-redirect",
    }
    assert set(PUBLIC_ROUTE_PATHS) == set(PUBLIC_ROUTES)


def test_route_access_of_an_unknown_name_is_none() -> None:
    """Mutant killed: an unknown route name resolving to a default class."""
    assert route_access("no_such_route") is None
    assert route_access("healthz") is None
    assert route_access("me") == OPERATIONS["me"].access


@pytest.fixture
def app() -> FastAPI:
    """The API with its docs routes, built without running its lifespan."""
    return create_fastapi_app(ApiSettings(docs_enabled=True))


@pytest.fixture
def docs_less_app() -> FastAPI:
    """The API without its docs routes, so the docs route names are free."""
    return create_fastapi_app(ApiSettings(docs_enabled=False))


async def _handler() -> dict[str, bool]:
    """Answer with a constant body."""
    return {"ok": True}


async def _raw(request: Request) -> PlainTextResponse:
    """Answer as a plain starlette endpoint."""
    del request
    return PlainTextResponse("raw")


async def _opaque_app(scope: Scope, receive: Receive, send: Send) -> None:
    """Stand for a mounted ASGI app that lists no routes."""
    del scope, receive, send


def test_every_route_is_classified_and_guarded(app: FastAPI) -> None:
    """Every served route is classified, and every non-public one runs the key check.

    The failure message lists each offending route, so CI names it.
    """
    violations = route_access_violations(app)

    assert violations == (), "\n".join(violations)


def test_gate_names_an_unclassified_route(app: FastAPI) -> None:
    """Mutant killed: a gate that passes a route missing from both tables."""
    app.add_api_route("/v1/unlisted", _handler, name="unlisted")

    assert route_access_violations(app) == (
        "GET /v1/unlisted (unlisted): no access classification",
    )


def test_gate_names_a_classified_route_without_the_key_check(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: a gate that checks only names, not that the route runs the key check."""
    monkeypatch.setitem(
        OPERATIONS,  # type: ignore[arg-type]  # the registry is a dict behind a Mapping type
        "sneaky",
        OperationSpec(protected(Action.SEARCH)),
    )
    app.add_api_route("/v1/sneaky", _handler, name="sneaky")

    assert route_access_violations(app) == ("GET /v1/sneaky (sneaky): no key check",)


def test_gate_names_a_plain_starlette_route(app: FastAPI) -> None:
    """Mutant killed: a gate that walks only ``APIRoute``, so a starlette route goes unseen."""
    app.add_route("/raw", _raw)

    assert route_access_violations(app) == ("GET,HEAD /raw (_raw): no access classification",)


def test_gate_reads_a_starlette_route_on_an_included_router(docs_less_app: FastAPI) -> None:
    """Mutant killed: an included plain route read without its path, name and methods.

    A public route at its pinned path would then fail, and a violation would name no route.
    """
    router = APIRouter()
    router.add_route("/docs", _raw, name="swagger_ui_html")
    router.add_route("/raw", _raw)
    docs_less_app.include_router(router)

    assert route_access_violations(docs_less_app) == (
        "GET,HEAD /raw (_raw): no access classification",
    )


def test_gate_names_a_classified_starlette_route_without_the_key_check(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: ``return True`` for a classified route FastAPI built no dependant for."""
    monkeypatch.setitem(
        OPERATIONS,  # type: ignore[arg-type]  # the registry is a dict behind a Mapping type
        "raw_op",
        OperationSpec(protected(Action.SEARCH)),
    )
    app.add_route("/v1/raw", _raw, name="raw_op")

    assert route_access_violations(app) == ("GET,HEAD /v1/raw (raw_op): no key check",)


def test_gate_names_a_public_route_under_v1(docs_less_app: FastAPI) -> None:
    """Mutant killed: a public name accepted at any path, which serves ``/v1`` without a key."""
    docs_less_app.add_api_route("/v1/openapi.json", _handler, name="openapi")

    assert route_access_violations(docs_less_app) == (
        "GET /v1/openapi.json (openapi): public route under /v1",
    )


def test_gate_names_a_public_name_on_another_path(app: FastAPI, docs_less_app: FastAPI) -> None:
    """Mutant killed: a public route matched by name only, which serves any path without a key.

    The docs-less app has no route of that name already, so only the pinned path catches it.
    """
    app.add_route("/data", _raw, name="healthz")
    docs_less_app.add_route("/data", _raw, name="swagger_ui_html")

    assert "GET,HEAD /data (healthz): public route away from its pinned path /healthz" in (
        route_access_violations(app)
    )
    assert route_access_violations(docs_less_app) == (
        "GET,HEAD /data (swagger_ui_html): public route away from its pinned path /docs",
    )


def test_gate_names_a_host_route(app: FastAPI) -> None:
    """Mutant killed: a gate that crashes on a route with no path instead of naming it."""
    app.host("api.example.com", _opaque_app, name="api_host")

    assert route_access_violations(app) == ("ANY <no path> (api_host): no path to check",)


def test_gate_names_routes_that_share_a_name(app: FastAPI) -> None:
    """Mutant killed: names compared as a set, so a second ``me`` route hides behind the first."""
    router = APIRouter(prefix="/v1", dependencies=[Depends(authorize_request)])
    router.add_api_route("/me-copy", _handler, name="me")
    app.include_router(router)

    assert route_access_violations(app) == (
        "GET /v1/me (me): route name shared with another route",
        "GET /v1/me-copy (me): route name shared with another route",
    )


def test_started_app_overrides_nothing_and_adds_no_route(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate reads routes as built, so start-up must not override a dependency or add a route.

    Mutant killed: an override of ``authorize_request`` or of its own dependencies, or a
    route the lifespan registers, neither of which the build-time gate can see.
    """
    monkeypatch.setattr(api_app, "select_app_service", lambda: (MockAppService(), "test"))

    assert app.dependency_overrides == {}
    with TestClient(app):
        assert app.dependency_overrides == {}
        assert route_access_violations(app) == ()


def test_gate_names_a_stale_registry_entry(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutant killed: a gate that only walks routes, so a renamed route leaves a dead entry."""
    monkeypatch.setitem(
        OPERATIONS,  # type: ignore[arg-type]  # the registry is a dict behind a Mapping type
        "ghost",
        OperationSpec(protected(Action.SEARCH)),
    )

    assert route_access_violations(app) == ("OPERATIONS (ghost): no route serves this entry",)


def test_gate_refuses_mounted_apps(app: FastAPI) -> None:
    """Mutant killed: a gate that trusts a mounted app, which can override its own key check."""
    inner = FastAPI(openapi_url=None)
    inner.add_api_route("/inner", _handler, name="inner", dependencies=[Depends(authorize_request)])
    inner.dependency_overrides[authorize_request] = lambda: None
    app.mount("/v1/sub", inner)
    app.mount("/files", _opaque_app, name="files")

    assert route_access_violations(app) == (
        "ANY /v1/sub (unnamed): serves a subtree the gate cannot check",
        "ANY /files (files): serves a subtree the gate cannot check",
    )


def test_gate_refuses_a_mount_on_an_included_router(docs_less_app: FastAPI) -> None:
    """Mutant killed: a mount read without its router's prefix, so ``/v1/docs`` looks public."""
    inner = FastAPI(openapi_url=None)
    inner.add_api_route("/docs", _handler, name="swagger_ui_html")
    router = APIRouter()
    router.mount("", inner)
    docs_less_app.include_router(router, prefix="/v1")

    assert route_access_violations(docs_less_app) == (
        "ANY /v1 (unnamed): serves a subtree the gate cannot check",
    )


def test_gate_refuses_a_mount_at_a_public_path(docs_less_app: FastAPI) -> None:
    """Mutant killed: a mount accepted as a public route, which opens every path below it."""
    docs_less_app.mount("/docs", _opaque_app, name="swagger_ui_html")

    assert route_access_violations(docs_less_app) == (
        "ANY /docs (swagger_ui_html): serves a subtree the gate cannot check",
    )


def test_gate_refuses_front_end_files(app: FastAPI, tmp_path: Path) -> None:
    """Mutant killed: a gate that reads only ``app.routes``, which omits front-end files."""
    router = APIRouter()
    router.frontend("/ui", directory=tmp_path)
    app.include_router(router, prefix="/v1")

    assert route_access_violations(app) == (
        "front-end files: serves a subtree the gate cannot check",
    )


def test_openapi_marks_every_operation_with_its_access(app: FastAPI) -> None:
    """Every ``/v1`` operation publishes its class, action and lowest grant role.

    Mutants killed: the legacy ``editor`` published instead of ``ingestor``, one operation
    left unmarked, and an operation without the 404 or the tenant parameters.
    """
    paths = app.openapi()["paths"]
    me = paths["/v1/me"]["get"]
    projects = paths["/v1/admin/projects"]["get"]
    connections = paths["/v1/admin/connections"]["get"]
    operations = [
        operation
        for path, item in paths.items()
        if path.startswith("/v1/")
        for operation in item.values()
    ]

    assert (me["x-access"], me["x-action"], me["x-min-role"]) == ("protected", "search", "reader")
    assert (projects["x-access"], projects["x-action"], projects["x-min-role"]) == (
        "admin",
        "manage_settings",
        "admin",
    )
    assert (connections["x-action"], connections["x-min-role"]) == ("view_sources", "ingestor")
    assert paths["/v1/chat/completions"]["post"]["x-access"] == "protected"
    assert paths["/v1/chat/sessions/{session_id}/messages"]["get"]["x-access"] == "protected"
    assert "x-access" not in paths["/healthz"]["get"]
    assert len(operations) == len(OPERATIONS)
    for operation in operations:
        name = operation["operationId"]
        assert operation["x-access"] == OPERATIONS[name].access.route_class, name
        for status in KEY_CHECK_ERRORS:
            schema = operation["responses"][status]["content"]["application/json"]["schema"]
            assert schema == ERROR_REF, (name, status)
        documented = {(parameter["name"], parameter["in"]) for parameter in operation["parameters"]}
        assert documented >= TENANT_PARAMETERS, name
