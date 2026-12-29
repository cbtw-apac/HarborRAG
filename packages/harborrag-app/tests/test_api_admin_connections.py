"""HTTP contract of the connection, project and source-type routes."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.domain.project import Project
from harborrag_core.testing.control_plane_fakes import FakeConnectionRepository
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.config.connectors.importing import ConnectionImportService
from harborrag_runtime.config.connectors.models import to_connector_config, validate
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = pytest.mark.unit

_PATH = "/v1/admin/projects/demo/connections/demo-tickets"
_ROUTE = "/v1/admin/projects/{project_id}/connections/{connection_id}"
_BODY = {
    "source_type": "jira",
    "name": "DEMO tickets",
    "credentials": {
        "base_url": "https://acme.atlassian.net",
        "email": "bot@acme.com",
        "api_token": "ATATT3xFfGF0-sentinel-9f2c",
    },
    "config": {"jql": "project = DEMO"},
}


class _ConnectionApp(MockAppService):
    """Mock app service carrying real connection and project services over fakes."""

    def __init__(self, world: ConnectionWorld) -> None:
        super().__init__()
        self.world = world
        self.connection_service = world.service
        self.ingestion_operations = world.operations
        self.project_service = ProjectService(
            control_plane=lambda: world.control_plane,
            runs=world.service._runs,
            connections=world.service,
        )


@pytest.fixture
def app_service() -> _ConnectionApp:
    """The connection app service over a world holding one demo project of tenant acme."""
    return _ConnectionApp(
        connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])
    )


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, app_service: _ConnectionApp, access: AccessFixture
) -> Iterator[TestClient]:
    """A test client of the app, signed in as the acme admin."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (app_service, "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app) as test_client:
        test_client.headers.update(access.headers("acme.admin"))
        yield test_client


def test_source_types_publish_every_v2_type(client: TestClient) -> None:
    """The five v2 source types are listed, Jira's API token secret and write-only."""
    response = client.get("/v1/admin/source-types")
    jira = next(item for item in response.json()["items"] if item["source_type"] == "jira")

    assert response.status_code == 200
    assert {item["source_type"] for item in response.json()["items"]} == {
        "jira",
        "confluence",
        "sharepoint",
        "local_file",
        "github",
    }
    assert jira["auth_methods"][0]["schema"]["properties"]["api_token"]["writeOnly"] is True
    assert jira["auth_methods"][0]["ui"]["api_token"]["widget"] == "secret"
    files = client.get("/v1/admin/source-types", params={"category": "files"}).json()["items"]
    assert {item["source_type"] for item in files} == {"sharepoint", "local_file"}


def test_three_calls_add_a_jira_connection(
    client: TestClient, app_service: _ConnectionApp, access: AccessFixture
) -> None:
    """A PUT creates the Jira connection with a masked token, then a POST starts a run."""
    created = client.put(_PATH, json=_BODY)
    started = client.post(
        "/v1/admin/ingestions", json={"project_id": "demo", "connection_id": "demo-tickets"}
    )

    body = created.json()
    assert created.status_code == 201
    assert created.headers["ETag"] == 'W/"rev-1"'
    assert body["connection_ref"] == "demo/demo-tickets"
    assert body["credentials"]["api_token"]["from"] == "stored"
    assert body["credentials"]["api_token"]["last4"] == "9f2c"
    assert body["created_by"] == body["updated_by"] == access.principal_id("acme.admin")
    assert "ingestion" not in body
    assert started.status_code == 202 and started.json()["ingestion_id"] == "ing_1"
    assert "sentinel" not in created.text

    read = client.get(_PATH)
    assert read.status_code == 200 and read.headers["ETag"] == 'W/"rev-1"'
    assert "sentinel" not in read.text

    unchanged = client.put(_PATH, json=_BODY, headers={"If-Match": 'W/"rev-1"'})
    assert unchanged.status_code == 200 and unchanged.headers["ETag"] == 'W/"rev-1"'
    assert unchanged.json()["updated_at"] == body["updated_at"]

    overwritten = client.put(
        _PATH, json={**_BODY, "name": "Renamed"}, headers={"If-Match": 'W/"rev-1"'}
    )
    assert overwritten.status_code == 200 and overwritten.headers["ETag"] == 'W/"rev-2"'


def test_connection_out_carries_its_access_source_id(
    client: TestClient, app_service: _ConnectionApp
) -> None:
    """Saved, read and listed connections name the source ID that access grants name.

    Mutant killed: the view leaves the stored row's ID out, or puts the connection's
    ``connection_id`` or ref in its place.
    """
    saved = client.put(_PATH, json=_BODY).json()
    read = client.get(_PATH).json()
    listed = client.get("/v1/admin/connections", params={"project_id": "demo"}).json()["items"]

    stored = asyncio.run(
        app_service.connection_service.stored(ConnectionKey("acme", "demo", "demo-tickets"))
    )
    assert stored.id not in {"demo-tickets", "demo/demo-tickets"}
    assert saved["source_id"] == read["source_id"] == stored.id
    assert [item["source_id"] for item in listed] == [stored.id]


def test_the_raw_token_reaches_no_log_line(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The raw API token is in no log line across create, run, rename, read and test."""
    caplog.set_level(logging.DEBUG)

    client.put(_PATH, json=_BODY)
    client.post(
        "/v1/admin/ingestions", json={"project_id": "demo", "connection_id": "demo-tickets"}
    )
    client.put(_PATH, json={**_BODY, "name": "Renamed"})
    client.get(_PATH)
    client.get("/v1/admin/connections")
    client.post(f"{_PATH}/test", json=_BODY)

    assert caplog.records
    assert "sentinel" not in caplog.text


def test_put_errors_follow_the_spec(client: TestClient) -> None:
    """PUT answers stale, duplicate, retyped, invalid and unknown bodies per the spec."""
    client.put(_PATH, json=_BODY)

    stale = client.put(_PATH, json=_BODY, headers={"If-Match": 'W/"rev-9"'})
    exists = client.put(_PATH, json=_BODY, headers={"If-None-Match": "*"})
    other_type = client.put(
        _PATH, json={**_BODY, "source_type": "confluence", "config": {"space_key": "ENG"}}
    )
    bad_field = client.put(
        _PATH, json={**_BODY, "credentials": {**_BODY["credentials"], "base_url": "nope"}}
    )
    unknown_type = client.put(_PATH, json={**_BODY, "source_type": "notion"})
    no_project = client.put("/v1/admin/projects/missing/connections/x", json=_BODY)
    bad_id = client.put("/v1/admin/projects/demo/connections/Bad%20Id", json=_BODY)

    assert (stale.status_code, stale.json()["error"]["code"]) == (412, "precondition_failed")
    assert (exists.status_code, exists.json()["error"]["code"]) == (412, "precondition_failed")
    assert (other_type.status_code, other_type.json()["error"]["code"]) == (409, "immutable_field")
    assert other_type.json()["error"]["details"] == {"field": "source_type"}
    assert (bad_field.status_code, bad_field.json()["error"]["code"]) == (422, "validation_error")
    assert bad_field.json()["error"]["details"] == [
        {
            "field": "credentials.base_url",
            "issue": "must be an https:// URL without a user or password in it",
        }
    ]
    assert (unknown_type.status_code, unknown_type.json()["error"]["code"]) == (
        422,
        "validation_error",
    )
    assert unknown_type.json()["error"]["details"][0]["field"] == "source_type"
    assert (no_project.status_code, no_project.json()["error"]["code"]) == (404, "not_found")
    assert bad_id.status_code == 422
    assert stale.json()["error"]["trace_id"]


def test_list_test_sync_and_delete(
    client: TestClient, app_service: _ConnectionApp, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Listing, testing, syncing and deleting behave per spec, including a busy delete."""
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", str(tmp_path))
    client.put(_PATH, json=_BODY)

    listed = client.get("/v1/admin/connections", params={"project_id": "demo", "limit": 1})
    tested = client.post(
        f"{_PATH}/test",
        json={"source_type": "local_file", "config": {"source_path": str(tmp_path / "nope")}},
    )
    target = {"project_id": "demo", "connection_id": "demo-tickets"}
    synced = client.post("/v1/admin/ingestions", json={**target, "mode": "force"})
    app_service.world.runs.active = app_service.world.runs.tasks["ing_1"]
    again = client.post("/v1/admin/ingestions", json=target)
    busy_delete = client.delete(_PATH)
    app_service.world.runs.active = None
    deleted = client.delete(_PATH, params={"purge": "true"})

    assert listed.status_code == 200 and listed.json()["next_cursor"] is None
    assert [item["connection_ref"] for item in listed.json()["items"]] == ["demo/demo-tickets"]
    assert tested.status_code == 200 and tested.json()["ok"] is False
    assert tested.json()["error_category"] == "unreachable"
    assert synced.status_code == 202
    assert synced.headers["Location"] == "/v1/admin/ingestions/ing_1"
    assert synced.json()["mode"] == "force"
    assert (again.status_code, again.json()["error"]["code"]) == (409, "already_running")
    assert again.json()["error"]["details"] == {"ingestion_id": "ing_1"}
    assert (busy_delete.status_code, busy_delete.json()["error"]["code"]) == (
        409,
        "already_running",
    )
    assert deleted.status_code == 202 and deleted.json()["job_id"].startswith("job_")


def test_the_list_filters_by_the_deleting_status_and_by_an_active_schedule(
    client: TestClient, app_service: _ConnectionApp
) -> None:
    """The list filters by the deleting status and by having an active schedule."""
    client.put(_PATH, json=_BODY)
    client.put("/v1/admin/projects/demo/connections/demo-wiki", json=_BODY)
    connections = app_service.world.control_plane.connections
    assert isinstance(connections, FakeConnectionRepository)
    connections.active_schedules = {("acme", "demo", "demo-wiki")}
    leaving = next(c for c in connections.connections.values() if c.connection_id == "demo-tickets")
    leaving.status = "deleting"

    def refs(**params: str) -> list[str]:
        response = client.get("/v1/admin/connections", params=params)
        assert response.status_code == 200
        return [item["connection_ref"] for item in response.json()["items"]]

    assert refs(status="deleting") == ["demo/demo-tickets"]
    assert refs(status="active") == ["demo/demo-wiki"]
    assert refs(scheduled="true") == ["demo/demo-wiki"]
    assert refs(scheduled="false") == ["demo/demo-tickets"]
    assert refs() == ["demo/demo-tickets", "demo/demo-wiki"]


def test_a_connection_without_schedules_has_no_next_run(client: TestClient) -> None:
    """A connection with no schedule has a null next_run_at on create, read and list."""
    created = client.put(_PATH, json=_BODY)

    listed = client.get("/v1/admin/connections").json()["items"]

    assert created.json()["next_run_at"] is None
    assert client.get(_PATH).json()["next_run_at"] is None
    assert [item["next_run_at"] for item in listed] == [None]


def test_projects_and_reader_chips(client: TestClient, access: AccessFixture) -> None:
    """Projects are created, renamed and deleted, and a tenant reader sees connections."""
    created = client.put("/v1/admin/projects/hr", json={"project_name": "HR"})
    updated = client.put(
        "/v1/admin/projects/hr", json={"project_name": "HR team"}, headers={"If-Match": 'W/"rev-1"'}
    )
    listed = client.get("/v1/admin/projects")
    client.put(_PATH, json=_BODY)
    in_use = client.delete("/v1/admin/projects/demo")
    empty = client.delete("/v1/admin/projects/hr")
    reader = access.headers("acme.reader")
    chips = client.get("/v1/projects/demo/connections", headers=reader)
    forbidden = client.get("/v1/admin/projects", headers=reader)

    assert created.status_code == 201 and created.headers["ETag"] == 'W/"rev-1"'
    assert updated.status_code == 200 and updated.json()["project_name"] == "HR team"
    assert [item["project_id"] for item in listed.json()["items"]] == ["demo", "hr"]
    assert (in_use.status_code, in_use.json()["error"]["code"]) == (409, "in_use")
    assert in_use.json()["error"]["details"] == {"connection_refs": ["demo/demo-tickets"]}
    assert empty.status_code == 204
    assert chips.status_code == 200 and chips.json()["items"][0]["documents"] == 7
    assert (forbidden.status_code, forbidden.json()["error"]["code"]) == (403, "forbidden")


async def _import_projects(world: ConnectionWorld, *project_ids: str) -> tuple[str, ...]:
    """Import a connector file with one entry per project; return the projects it created."""
    service = ConnectionImportService(
        projects=world.control_plane.projects,
        connections=world.control_plane.connections,
        environ={"CONFLUENCE_EMAIL": "bot@example.com"},
    )
    connectors = {
        f"wiki-{number}": {
            "provider": "confluence",
            "project_id": project_id,
            "settings": {"base_url": "https://acme.atlassian.net/wiki", "space_key": "ENG"},
            "secrets": {"token_env": "CONFLUENCE_TOKEN", "email_env": "CONFLUENCE_EMAIL"},
        }
        for number, project_id in enumerate(project_ids, start=1)
    }
    plan = await service.plan(
        json.dumps({"version": 1, "connectors": connectors}), tenant_id="acme"
    )
    return (await service.apply(plan)).projects_created


def test_a_project_imported_under_an_id_put_refuses_is_listed_and_read(
    client: TestClient, app_service: _ConnectionApp
) -> None:
    """An import keeps the project IDs of its file, so the list and the read show any of them."""
    imported = asyncio.run(_import_projects(app_service.world, "Team.A", "_internal"))
    refused = client.put("/v1/admin/projects/Team.A", json={"project_name": "Team A"})

    pages: list[tuple[int, list[str]]] = []
    params: dict[str, Any] = {"limit": 1}
    while "cursor" not in params or params["cursor"] is not None:
        page = client.get("/v1/admin/projects", params=params)
        pages.append((page.status_code, [item["project_id"] for item in page.json()["items"]]))
        params["cursor"] = page.json()["next_cursor"]
    read = [client.get(f"/v1/admin/projects/{project_id}") for project_id in imported]

    assert imported == ("Team.A", "_internal")
    assert refused.status_code == 422
    assert pages == [(200, ["Team.A"]), (200, ["_internal"]), (200, ["demo"])]
    assert [(item.status_code, item.json()["project_id"]) for item in read] == [
        (200, "Team.A"),
        (200, "_internal"),
    ]


def test_the_tenant_comes_from_the_credential_or_x_tenant_id(
    client: TestClient,
) -> None:
    """The tenant comes from the credential or X-Tenant-Id, and a foreign one gets 404."""
    own = client.get("/v1/admin/connections")
    picked = client.get("/v1/admin/connections", headers={"X-Tenant-Id": "acme"})
    foreign = client.get("/v1/admin/connections", headers={"X-Tenant-Id": "other"})

    assert own.status_code == 200
    assert picked.status_code == 200
    assert (foreign.status_code, foreign.json()["error"]["code"]) == (404, "not_found")


def test_listing_ingestions_is_not_deprecated(client: TestClient) -> None:
    """Listing ingestions carries no Deprecation header."""
    assert "Deprecation" not in client.get("/v1/admin/ingestions").headers


def test_openapi_documents_the_connection_routes(client: TestClient) -> None:
    """OpenAPI documents the connection routes, not the removed sync and v1 routes."""
    schema = client.app.openapi()  # type: ignore[attr-defined]
    paths = schema["paths"]

    assert set(
        paths[_PATH.replace("demo-tickets", "{connection_id}").replace("demo", "{project_id}")]
    ) == {
        "get",
        "put",
        "delete",
    }
    assert "post" in paths["/v1/admin/projects/{project_id}/connections/{connection_id}/test"]
    assert "/v1/admin/projects/{project_id}/connections/{connection_id}/sync" not in paths
    assert set(paths["/v1/admin/ingestions"]) == {"get", "post"}
    assert "/v1/connections" not in paths
    assert "/api/v1/sources" not in paths


def test_local_connections_stay_inside_the_source_root(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A local path outside the source root gets 422, and one inside it is created."""
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", str(tmp_path))
    body = {"source_type": "local_file", "credentials": {}, "config": {"source_path": "/proc/self"}}

    refused = client.put("/v1/admin/projects/demo/connections/files", json=body)
    accepted = client.put(
        "/v1/admin/projects/demo/connections/files",
        json={**body, "config": {"source_path": str(tmp_path)}},
    )

    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "validation_error")
    assert refused.json()["error"]["details"][0]["field"] == "config.source_path"
    assert accepted.status_code == 201


def _templates(client: TestClient, route: str, method: str) -> dict[str, Any]:
    operation = client.app.openapi()["paths"][route][method]  # type: ignore[attr-defined]
    return operation["requestBody"]["content"]["application/json"]["examples"]


def test_templates_are_offered_per_setup(client: TestClient) -> None:
    """The PUT route offers one named template per setup, each described as a template."""
    templates = _templates(client, _ROUTE, "put")

    assert {name: template["summary"] for name, template in templates.items()} == {
        "jira-cloud": "Jira Cloud",
        "jira-datacenter": "Jira Data Center",
        "confluence-cloud": "Confluence Cloud",
        "confluence-datacenter": "Confluence Data Center",
        "sharepoint-app": "SharePoint app registration",
        "sharepoint-device_code": "SharePoint device-code sign-in",
        "local_file-folder": "Local files",
        "github-public": "GitHub public repository",
        "github-token": "GitHub private repository",
    }
    assert all(template["description"].startswith("Template: ") for template in templates.values())
    assert not any("sync_now" in template["value"] for template in templates.values())
    for template in templates.values():
        assert {"allowed_extensions", "excluded_extensions"} <= set(template["value"]["config"])


def test_every_template_creates_a_connection_that_builds_its_connector(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every published template creates a connection whose connector then builds."""
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", "/data/sources")
    monkeypatch.delenv("LOCAL_SOURCE_PATH", raising=False)
    templates = _templates(client, _ROUTE, "put")

    created = {
        name: client.put(
            f"/v1/admin/projects/demo/connections/{name.replace('_', '-')}",
            json=template["value"],
        )
        for name, template in templates.items()
    }
    monkeypatch.delenv("HARBORRAG_LOCAL_SOURCE_ROOT")
    built = {}
    for name, template in templates.items():
        body = template["value"]
        config = (
            {**body["config"], "source_path": str(tmp_path)}
            if "source_path" in body["config"]
            else body["config"]
        )
        checked = validate(body["source_type"], body["credentials"], config, body["advanced"])
        built[name] = to_connector_config(
            body["source_type"],
            checked.credentials,
            checked.config,
            checked.tuning,
            {},
            tenant_id="acme",
        )

    assert {name: response.status_code for name, response in created.items()} == dict.fromkeys(
        templates, 201
    )
    assert created["jira-cloud"].json()["advanced"]["page_size"] == 50
    assert set(built) == set(templates)


def test_test_route_templates_are_the_put_bodies(client: TestClient) -> None:
    """The test route offers exactly the example bodies of the PUT route."""
    paths = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    put = paths[_ROUTE]["put"]["requestBody"]["content"]["application/json"]["examples"]
    test = paths[f"{_ROUTE}/test"]["post"]["requestBody"]["content"]["application/json"]

    assert {name: example["value"] for name, example in test["examples"].items()} == {
        name: example["value"] for name, example in put.items()
    }
    assert paths[_ROUTE]["put"]["summary"] == "Create or replace a connection"


def test_a_project_named_by_its_display_name_points_at_its_id(client: TestClient) -> None:
    """A display name used as a project ID answers 404 with a did-you-mean hint."""
    response = client.put("/v1/admin/projects/DEMO/connections/demo-tickets", json=_BODY)

    assert response.status_code == 404
    assert response.json()["error"]["message"] == "project 'DEMO' not found; did you mean 'demo'?"


def test_advanced_settings_are_kept_replaced_and_reset(client: TestClient) -> None:
    """Advanced settings are kept when omitted, replaced when sent, reset when empty."""
    created = client.put(_PATH, json={**_BODY, "advanced": {"page_size": 20}})
    kept = client.put(_PATH, json=_BODY)
    read_kept = client.get(_PATH)
    listed_kept = client.get("/v1/admin/connections", params={"project_id": "demo"})
    replaced = client.put(_PATH, json={**_BODY, "advanced": {"page_size": None, "max_retries": 5}})
    reset = client.put(_PATH, json={**_BODY, "advanced": {}})
    refused = client.put(_PATH, json={**_BODY, "advanced": {"page_size": 0}})
    too_large = client.put(_PATH, json={**_BODY, "advanced": {"page_size": 101}})

    assert created.status_code == 201
    assert created.json()["advanced"] == {"page_size": 20}
    assert kept.json()["advanced"] == {"page_size": 20}
    assert read_kept.json()["advanced"] == {"page_size": 20}
    assert listed_kept.json()["items"][0]["advanced"] == {"page_size": 20}
    assert kept.headers["ETag"] == 'W/"rev-1"'
    assert replaced.json()["advanced"] == {"max_retries": 5}
    assert replaced.headers["ETag"] == 'W/"rev-2"'
    assert reset.json()["advanced"] == {}
    assert refused.status_code == 422
    assert refused.json()["error"]["details"][0]["field"] == "advanced.page_size"
    assert too_large.json()["error"]["details"][0]["field"] == "advanced.page_size"
    assert client.get(_PATH).json()["advanced"] == {}


@pytest.mark.parametrize("advanced", [None, {}], ids=["null", "empty"])
def test_connection_created_without_advanced_settings_stores_no_overrides(
    client: TestClient, advanced: dict[str, Any] | None
) -> None:
    created = client.put(_PATH, json={**_BODY, "advanced": advanced})
    read = client.get(_PATH)
    omitted = client.put(_PATH, json=_BODY)
    echoed = client.put(_PATH, json={**_BODY, "advanced": read.json()["advanced"]})

    assert created.status_code == 201
    assert created.json()["advanced"] == {}
    assert read.json()["advanced"] == {}
    assert omitted.json()["advanced"] == {}
    assert omitted.headers["ETag"] == created.headers["ETag"]
    assert echoed.headers["ETag"] == created.headers["ETag"]


def test_sharepoint_page_size_above_100_is_refused_without_saving(client: TestClient) -> None:
    """A SharePoint page size above 100 gets 422 on create and update, saving nothing."""
    body = _templates(client, _ROUTE, "put")["sharepoint-device_code"]["value"]
    path = "/v1/admin/projects/demo/connections/sharepoint-docs"

    refused_create = client.put(path, json={**body, "advanced": {"page_size": 200}})
    missing = client.get(path)
    created = client.put(path, json={**body, "advanced": {"page_size": 100}})
    refused_update = client.put(path, json={**body, "advanced": {"page_size": 200}})
    stored = client.get(path)

    for refused in (refused_create, refused_update):
        assert refused.status_code == 422
        assert refused.json()["error"]["details"][0]["field"] == "advanced.page_size"
    assert missing.status_code == 404
    assert created.status_code == 201
    assert stored.json()["advanced"] == {"page_size": 100}
    assert stored.headers["ETag"] == created.headers["ETag"]


def test_source_types_publish_their_advanced_schema(client: TestClient) -> None:
    """Source types publish an advanced schema and UI group that include the page size."""
    items = {
        item["source_type"]: item for item in client.get("/v1/admin/source-types").json()["items"]
    }

    assert "page_size" in items["jira"]["advanced_schema"]["properties"]
    assert items["jira"]["ui"]["page_size"]["group"] == "Advanced"


def test_a_read_body_sent_back_keeps_its_secrets(client: TestClient) -> None:
    """A body read from the API and sent back unchanged keeps the stored secrets."""
    created = client.put(_PATH, json=_BODY)
    read = client.get(_PATH).json()

    echoed = client.put(
        _PATH,
        json={
            "source_type": "jira",
            "name": "Renamed",
            "credentials": read["credentials"],
            "config": read["config"],
        },
        headers={"If-Match": "*"},
    )

    assert created.status_code == 201
    assert echoed.status_code == 200 and echoed.headers["ETag"] == 'W/"rev-2"'
    body = echoed.json()
    assert body["name"] == "Renamed"
    assert body["credentials"]["api_token"]["last4"] == read["credentials"]["api_token"]["last4"]


def test_put_body_schema_documents_method_and_secret_shapes(client: TestClient) -> None:
    """The PUT body schema lists the auth methods and the shapes of a credential value."""
    schemas = client.app.openapi()["components"]["schemas"]  # type: ignore[attr-defined]
    credentials = schemas["ConnectionWriteRequest"]["properties"]["credentials"]

    assert credentials["properties"]["method"]["enum"] == [
        "api_token",
        "oauth",
        "pat",
        "app",
        "none",
    ]
    titles = [option.get("title") for option in credentials["additionalProperties"]["anyOf"]]
    assert titles == [None, "SecretRef", "SecretStatus", None]


@pytest.mark.parametrize(
    "source_type", ["jira", "confluence", "github", "sharepoint"], ids=lambda name: name
)
def test_a_body_built_only_from_the_published_schema_is_accepted(
    client: TestClient, source_type: str
) -> None:
    """A body built only from a type's published schemas is accepted per auth method."""
    described = next(
        item
        for item in client.get("/v1/admin/source-types").json()["items"]
        if item["source_type"] == source_type
    )
    config = _sample(described["config_schema"])

    for method in described["auth_methods"]:
        body = {
            "source_type": source_type,
            "credentials": _sample(method["schema"]),
            "config": config,
        }
        response = client.put(
            f"/v1/admin/projects/demo/connections/{source_type}-{method['auth_method_id']}",
            json=body,
        )

        assert response.status_code == 201, (method["auth_method_id"], response.json())


def _sample(schema: dict[str, Any]) -> dict[str, Any]:
    """Fill ``schema``'s required fields and first ``anyOf`` branch from it alone."""
    required = list(schema.get("required", []))
    for option in schema.get("anyOf", [])[:1]:
        required.extend(option.get("required", []))
    values: dict[str, Any] = {}
    for name in required:
        prop = schema["properties"][name]
        if "const" in prop:
            values[name] = prop["const"]
        elif prop.get("format") == "email":
            values[name] = "bot@acme.com"
        elif prop.get("format") == "uri":
            values[name] = "https://acme.example.com/sites/knowledge"
        else:
            values[name] = "sample-value-1234"
    return values


def test_local_connections_need_a_source_root_through_the_api(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A local connection is refused on put and test until a source root is set."""
    monkeypatch.delenv("HARBORRAG_LOCAL_SOURCE_ROOT", raising=False)
    monkeypatch.delenv("LOCAL_SOURCE_PATH", raising=False)
    body = {"source_type": "local_file", "credentials": {}, "config": {"source_path": "/proc/self"}}

    put = client.put("/v1/admin/projects/demo/connections/secrets", json=body)
    tested = client.post("/v1/admin/projects/demo/connections/secrets/test", json=body)
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", str(tmp_path))
    inside = client.put(
        "/v1/admin/projects/demo/connections/docs",
        json={**body, "config": {"source_path": str(tmp_path)}},
    )

    for response in (put, tested):
        assert response.status_code == 422
        assert response.json()["error"]["details"][0]["field"] == "config.source_path"
        assert "HARBORRAG_LOCAL_SOURCE_ROOT" in response.json()["error"]["details"][0]["issue"]
    assert inside.status_code == 201
