"""IDs and names in requests: refused when no store can hold them, kept when one does.

PostgreSQL cannot store a NUL, so an ID sent on with one reads as a failure of the store.
Every served path and query is walked, so a new route is covered too.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager
from urllib.parse import quote

import pytest
from app_test_access import AccessFixture, envelope
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from test_api_admin_connections import _PATH, _ConnectionApp

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.domain.project import Project
from harborrag_runtime.testing.connection_fakes import connection_world

pytestmark = pytest.mark.unit

_ID_NAMES = {
    "project_id",
    "connection_id",
    "connection_ref",
    "ingestion_id",
    "schedule_id",
    "source_id",
}
_PICKER = "/v1/projects/{project_id}/connections"
"""Answers not found, never 422, for an ID no project can have."""
_SCHEDULES = "/v1/admin/schedules"
"""Its ``POST`` answers 400, not 422, to a body that fails validation."""


def _project(project_id: str) -> Project:
    """A project of tenant ``acme``."""
    return Project(id=project_id, name="Demo", collection="demo", tenant_id="acme")


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """An app over the project ``demo``, with rate limits above what one test sends."""
    service = _ConnectionApp(connection_world([_project("demo")]))
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    settings = ApiSettings(
        http_rate_default=1000,
        api_requests_per_minute=1000,
        api_requests_per_minute_per_user=1000,
        api_requests_per_minute_per_tenant=1000,
    )
    return create_fastapi_app(settings)


def _admin(app: FastAPI, access: AccessFixture) -> AbstractContextManager[TestClient]:
    """A client of ``app`` for the admin of tenant ``acme``."""
    return TestClient(app, headers=access.headers("acme.admin"), raise_server_exceptions=False)


@pytest.fixture
def client(app: FastAPI, access: AccessFixture) -> Iterator[TestClient]:
    """The admin's client with the app's lifespan running."""
    with _admin(app, access) as test_client:
        yield test_client


def _unstorable(name: str) -> dict[str, str]:
    """Return the values ``name`` must refuse: two control characters and one that is too long."""
    limit = 192 if name.endswith("connection_ref") else 128
    return {"nul": "demo\x00", "control": "demo\x1f", "too long": "d" * (limit + 1)}


def _refuses(response: Response, field: str, status: int = 422) -> bool:
    """Whether ``response`` has ``status`` and names ``field``."""
    if response.status_code != status:
        return False
    details = envelope(response)["details"]
    return isinstance(details, list) and field in {detail["field"] for detail in details}


def _id_parameters(app: FastAPI) -> list[tuple[str, str, str, str]]:
    """Return the method, path, location and name of every path and query ID."""
    return [
        (method, path, parameter["in"], parameter["name"])
        for path, operations in app.openapi()["paths"].items()
        for method, operation in operations.items()
        for parameter in operation.get("parameters", [])
        if path != _PICKER and parameter["name"] in _ID_NAMES
    ]


def test_an_id_no_store_can_hold_is_refused_in_every_path_and_query(
    app: FastAPI, client: TestClient
) -> None:
    """Mutant killed: an ID taken as any text, so a NUL answers 500 or as a store outage."""
    let_through = []
    parameters = _id_parameters(app)
    for method, path, location, name in parameters:
        for kind, value in _unstorable(name).items():
            in_path = quote(value, safe="") if location == "path" else "demo"
            url = path.replace(f"{{{name}}}", in_path)
            for other in _ID_NAMES:
                url = url.replace(f"{{{other}}}", "demo")
            query = {name: value} if location == "query" else {}
            if not _refuses(client.request(method, url, params=query), name):
                let_through.append((method, path, name, kind))

    assert {name for _, _, _, name in parameters} == _ID_NAMES
    assert let_through == []


def _body(field: str, value: str) -> dict[str, object]:
    """Return a body that holds only ``field``, a dotted path."""
    name, _, nested = field.partition(".")
    return {name: _body(nested, value) if nested else value}


@pytest.mark.parametrize("kind", ["nul", "control", "too long"])
@pytest.mark.parametrize(
    ("method", "path", "field"),
    [
        ("POST", "/v1/admin/ingestions", "project_id"),
        ("POST", _SCHEDULES, "project_id"),
        ("POST", _SCHEDULES, "source_id"),
        ("POST", "/v1/admin/failures/retry", "filter.connection_ref"),
        ("POST", "/v1/chat/sessions", "project_id"),
    ],
)
def test_an_id_no_store_can_hold_is_refused_in_a_body(
    client: TestClient, method: str, path: str, field: str, kind: str
) -> None:
    """Mutant killed: a body ID checked for its length only, or not at all."""
    response = client.request(method, path, json=_body(field, _unstorable(field)[kind]))

    assert _refuses(response, field, 400 if path == _SCHEDULES else 422), response.text


@pytest.mark.parametrize(
    ("method", "path", "field"),
    [
        ("PUT", "/v1/admin/projects/demo", "project_name"),
        ("PUT", "/v1/admin/projects/demo", "project_description"),
        ("PUT", _PATH, "name"),
        ("POST", f"{_PATH}/test", "name"),
    ],
)
def test_a_name_with_a_nul_is_refused(
    client: TestClient, method: str, path: str, field: str
) -> None:
    """Mutant killed: a name checked for its length only, so a NUL reaches the database."""
    response = client.request(method, path, json=_body(field, "Demo\x00"))

    assert _refuses(response, field), response.text


def test_a_project_description_keeps_its_line_breaks(client: TestClient) -> None:
    """Mutant killed: the ID pattern used for text, which refuses every control character."""
    body = {"project_name": "Notes", "project_description": "First line\n\tSecond line"}

    saved = client.put("/v1/admin/projects/notes", json=body)

    assert saved.status_code == 201, saved.text
    assert saved.json()["project_description"] == "First line\n\tSecond line"


@pytest.mark.parametrize("project_id", ["_internal", "Team.A", "r&d", "café", "p" * 128])
def test_an_imported_project_stays_reachable_by_its_id(
    monkeypatch: pytest.MonkeyPatch, access: AccessFixture, project_id: str
) -> None:
    """A project the connector file named freely can be chatted with, filtered on, run and deleted.

    Mutant killed: the pattern of new IDs, or the one search takes, used to look a project up.
    """
    service = _ConnectionApp(connection_world([_project(project_id)]))
    service.known_projects = {project_id}
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    target = {"project_id": project_id, "connection_id": "gone"}
    with _admin(create_fastapi_app(ApiSettings()), access) as client:
        session = client.post("/v1/chat/sessions", json={"project_id": project_id})
        listed = client.get("/v1/admin/connections", params={"project_id": project_id})
        started = client.post("/v1/admin/ingestions", json=target)
        deleted = client.delete(f"/v1/admin/projects/{quote(project_id, safe='')}")

    assert session.status_code == 201, session.text
    assert session.json()["project_id"] == project_id
    assert listed.status_code == 200, listed.text
    assert envelope(started)["code"] == "reference_not_found"
    assert deleted.status_code == 204, deleted.text
