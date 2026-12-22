"""What the ``/v1/admin`` access routes refuse before the admin service runs.

A request that names another tenant than the key's own, and an ID the store cannot hold.
Every served access route is walked, so a new one is covered too.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from app_test_access import AccessFixture, access_fixture, envelope
from app_test_fixtures import MockAppService
from fastapi import FastAPI
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import api_routes
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations.contract import OPERATIONS
from harborrag_core.schemas.ids import TenantId, new_grant_id
from harborrag_core.security.access_rules import Action
from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_A, TENANT_B
from harborrag_core.security.grants import Grant, GrantRole, ResourceRef

pytestmark = [pytest.mark.unit, pytest.mark.acl]

NUL_ID = "grp_%00"
"""An ID with a NUL in a URL, which PostgreSQL cannot store."""


@pytest.fixture
def access() -> AccessFixture:
    """The whole canary corpus, with ``acl.admin`` made an admin of every tenant."""
    access = access_fixture(CANARY_CORPUS)
    everywhere = ResourceRef(TenantId(TENANT_A), all_tenants=True)
    access.store.seed_grant(
        Grant(new_grant_id(), access.store.group_id("ACL-Admins"), everywhere, GrantRole.ADMIN)
    )
    return access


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


def _access_routes(app: FastAPI, item_id: str) -> list[tuple[str, str]]:
    """Return the method and path of every access route, with ``item_id`` for each path ID."""
    return [
        (method, re.sub(r"\{[^}]+\}", item_id, route.path))
        for route in api_routes(app.routes)
        if route.name in OPERATIONS and OPERATIONS[route.name].access.action is Action.MANAGE_ACCESS
        for method in sorted(route.methods)
    ]


@pytest.mark.parametrize("by", ["header", "query"])
def test_naming_another_tenant_is_refused_on_every_access_route(
    app: FastAPI, client: TestClient, access: AccessFixture, by: str
) -> None:
    """An admin of every tenant cannot change its own tenant while naming another one.

    The key check lets it act in TENANT-B, but the service always acts in the key's own
    tenant. Mutant killed: the named tenant ignored, so a user meant for TENANT-B is
    created in CANARY-TENANT-A and answered ``201``.
    """
    routes = _access_routes(app, "grp_" + "0" * 32)
    before = access.store.row_counts()
    headers = access.headers("acl.admin", **({"X-Tenant-Id": TENANT_B} if by == "header" else {}))
    params = {"tenant_id": TENANT_B} if by == "query" else {}

    answers = {
        (method, path): client.request(method, path, headers=headers, params=params)
        for method, path in routes
    }

    assert len(answers) == 15
    for route, response in answers.items():
        assert response.status_code == 422, (route, response.text)
        assert envelope(response)["details"] == [
            {"field": "tenant_id", "issue": "access is administered in the key's own tenant only"}
        ], route
    assert access.store.row_counts() == before


def test_naming_the_keys_own_tenant_is_served(client: TestClient, access: AccessFixture) -> None:
    """An admin of every tenant must name one, and its own works.

    Mutant killed: every named tenant refused, which leaves such an admin no way in.
    """
    headers = access.headers("acl.admin", **{"X-Tenant-Id": TENANT_A})

    created = client.post("/v1/admin/groups", json={"name": "Support"}, headers=headers)

    assert created.status_code == 201, created.text


def test_an_id_that_cannot_be_stored_is_refused_in_every_path(
    app: FastAPI, client: TestClient, access: AccessFixture
) -> None:
    """Mutant killed: a path ID checked for length only, so a NUL reads as a store outage."""
    headers = access.headers("acl.admin", **{"X-Tenant-Id": TENANT_A})
    routes = [route for route in _access_routes(app, NUL_ID) if NUL_ID in route[1]]

    answers = {
        (method, path): client.request(method, path, headers=headers, json={"user_id": "usr_1"})
        for method, path in routes
    }

    assert len(answers) == 6
    for route, response in answers.items():
        assert response.status_code == 422, (route, response.text)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/groups/grp_1/members", {"user_id": "usr_\x00"}),
        ("/grants", {"group_id": "grp_\x00", "role": "reader"}),
        ("/grants", {"group_id": "grp_1", "project_id": "p\x00", "role": "reader"}),
        (
            "/grants",
            {"group_id": "grp_1", "project_id": "p", "source_id": "s\x00", "role": "reader"},
        ),
        ("/keys", {"user_id": "usr_\x00", "name": "laptop", "expires_in_days": 7}),
        ("/keys", {"group_id": "grp_\x00", "name": "laptop", "expires_in_days": 7}),
    ],
)
def test_an_id_that_cannot_be_stored_is_refused_in_every_body(
    client: TestClient, access: AccessFixture, path: str, body: dict[str, object]
) -> None:
    """Mutant killed: a body ID checked for length only, so a NUL reads as a store outage."""
    headers = access.headers("acl.admin", **{"X-Tenant-Id": TENANT_A})

    response = client.post(f"/v1/admin{path}", json=body, headers=headers)

    assert response.status_code == 422, response.text
    assert envelope(response)["code"] == "validation_error"


@pytest.mark.parametrize("name", ["user_id", "document_id", "group_id"])
def test_an_id_that_cannot_be_stored_is_refused_in_a_query(
    client: TestClient, access: AccessFixture, name: str
) -> None:
    """Mutant killed: a query ID checked for length only, so a NUL reads as a store outage."""
    headers = access.headers("acl.admin", **{"X-Tenant-Id": TENANT_A})
    path = "grants" if name == "group_id" else "access/explain"
    params = {} if name == "group_id" else {"user_id": "usr_1", "document_id": "doc_1"}

    response = client.get(f"/v1/admin/{path}", params={**params, name: "x\x00"}, headers=headers)

    assert response.status_code == 422, response.text
