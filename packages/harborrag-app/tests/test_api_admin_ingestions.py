"""``POST /v1/admin/ingestions`` starts a run that ``Location`` reads; connections only store."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from test_api_admin_connections import _BODY, _PATH

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.domain.project import Project
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = pytest.mark.unit

_START = "/v1/admin/ingestions"
_TARGET = {"project_id": "demo", "connection_id": "demo-tickets"}


class _App(MockAppService):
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
def app_service() -> _App:
    """The app service double over one project and its connection services."""
    return _App(
        connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])
    )


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, app_service: _App, access: AccessFixture
) -> Iterator[TestClient]:
    """An ingestor's client of an app with one saved connection."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (app_service, "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app) as test_client:
        test_client.headers.update(access.headers("acme.ingestor"))
        assert test_client.put(_PATH, json=_BODY).status_code == 201
        yield test_client


def test_starting_an_ingestion_answers_202_with_its_location(client: TestClient) -> None:
    """A started run answers 202 with a ``Location`` naming its ID."""
    response = client.post(_START, json={**_TARGET, "mode": "force"})

    assert response.status_code == 202
    body = response.json()
    assert body["ingestion_id"] == "ing_1"
    assert response.headers["location"] == f"/v1/admin/ingestions/{body['ingestion_id']}"


def test_a_start_by_a_personal_key_records_its_person_as_the_trigger(
    client: TestClient, access: AccessFixture
) -> None:
    """A run started with a personal key records that key's person as a user trigger.

    Kills the mutant: every HTTP caller recorded as ``api_key``, so ``?trigger=user`` misses
    the runs people start with their own keys.
    """
    started = client.post(_START, json=_TARGET)

    assert started.json()["triggered_by"] == {
        "principal_type": "user",
        "principal_id": access.principal_id("acme.ingestor"),
    }
    assert (
        client.get(started.headers["location"]).json()["triggered_by"]
        == started.json()["triggered_by"]
    )


def test_the_location_header_reads_the_started_run(client: TestClient) -> None:
    """Following ``Location`` reads back the run the start answered."""
    started = client.post(_START, json=_TARGET)

    followed = client.get(started.headers["location"])

    assert followed.status_code == 200
    assert followed.json() == started.json()
    assert set(started.json()["links"]) == {"temporal", "grafana", "langfuse"}


def test_an_empty_mode_means_incremental(client: TestClient, app_service: _App) -> None:
    """A start with no mode runs incrementally, without forcing a reprocess."""
    response = client.post(_START, json=_TARGET)

    assert response.status_code == 202
    assert app_service.world.submitter.commands[-1].force_reprocess is False


def test_a_second_start_while_one_runs_is_refused(client: TestClient, app_service: _App) -> None:
    """A second start while a run is active is ``409 already_running`` naming that run."""
    client.post(_START, json=_TARGET)
    app_service.world.runs.active = app_service.world.runs.tasks["ing_1"]

    response = client.post(_START, json=_TARGET)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "already_running"
    assert response.json()["error"]["details"] == {"ingestion_id": "ing_1"}


@pytest.mark.parametrize(
    ("target", "field"),
    [
        ({"project_id": "missing", "connection_id": "demo-tickets"}, "project_id"),
        ({"project_id": "demo", "connection_id": "missing"}, "connection_id"),
    ],
)
def test_an_unknown_reference_names_its_field(
    client: TestClient, target: dict[str, str], field: str
) -> None:
    """An unknown project or connection is ``422 reference_not_found`` naming its field."""
    response = client.post(_START, json=target)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "reference_not_found"
    assert response.json()["error"]["details"] == {"field": field}


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"project_id": "demo"}, "connection_id"),
        ({**_TARGET, "mode": "full"}, "mode"),
        ({**_TARGET, "extra": True}, "body"),
        ({**_TARGET, "updated_after": "2026-11-01T09:00:00"}, "updated_after"),
        ({**_TARGET, "updated_after": "2026-11-01"}, "updated_after"),
    ],
)
def test_a_bad_body_is_a_validation_error(
    client: TestClient, body: dict[str, object], field: str
) -> None:
    """A body the schema refuses names its failing field; an unknown key fails on ``body``."""
    response = client.post(_START, json=body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert [item["field"] for item in response.json()["error"]["details"]] == [field]


def test_a_connection_that_fails_its_schema_is_refused_with_its_fields(
    client: TestClient, app_service: _App
) -> None:
    """A stored connection missing a credential is refused with that field, and nothing runs."""
    connections = app_service.world.control_plane.connections
    stored = asyncio.run(
        connections.get(tenant_id="acme", project_id="demo", connection_id="demo-tickets")
    )
    assert stored is not None
    credentials = {k: v for k, v in stored.credentials.items() if k != "email"}
    asyncio.run(connections.put(replace(stored, credentials=credentials, status="error")))

    response = client.post(_START, json=_TARGET)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["details"] == [
        {"field": "credentials.email", "issue": "required"}
    ]
    assert app_service.world.submitter.commands == []


def test_a_scoped_run_is_not_supported_yet(client: TestClient) -> None:
    """A run limited to named items answers ``501 not_supported``."""
    response = client.post(_START, json={**_TARGET, "item_refs": ["DEMO-1"]})

    assert response.status_code == 501
    assert response.json()["error"]["code"] == "not_supported"


def test_a_reader_cannot_start_an_ingestion(client: TestClient, access: AccessFixture) -> None:
    """A reader's key gets 403 ``forbidden`` from the start route."""
    response = client.post(_START, json=_TARGET, headers=access.headers("acme.reader"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


def test_the_connection_sync_route_is_gone(client: TestClient) -> None:
    """The removed connection sync route answers 404 and is not in the OpenAPI document."""
    response = client.post(f"{_PATH}/sync", json={})

    assert response.status_code == 404
    assert (
        "/v1/admin/projects/{project_id}/connections/{connection_id}/sync"
        not in (
            client.app.openapi()["paths"]  # type: ignore[attr-defined]
        )
    )


def test_saving_a_connection_starts_nothing(client: TestClient, app_service: _App) -> None:
    """A save never starts a run, and a ``sync_now`` key is refused as an unknown field."""
    refused = client.put(_PATH, json={**_BODY, "sync_now": True})
    saved = client.put(_PATH, json={**_BODY, "name": "Renamed"})

    assert refused.status_code == 422
    assert [item["field"] for item in refused.json()["error"]["details"]] == ["body"]
    assert saved.status_code == 200
    assert "ingestion" not in saved.json() and "sync_error" not in saved.json()
    assert app_service.world.submitter.commands == []
