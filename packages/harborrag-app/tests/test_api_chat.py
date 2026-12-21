"""Contract tests for session-oriented chat through the public HTTP API."""

from __future__ import annotations

import pytest
from app_test_access import AccessFixture, access_fixture, tenant_roles_corpus
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_runtime.chat import ChatPrompt

pytestmark = pytest.mark.unit


@pytest.fixture
def access() -> AccessFixture:
    """Role keys of the DEFAULT, ACME and OTHER tenants."""
    return access_fixture(tenant_roles_corpus(("DEFAULT", "ACME", "OTHER")))


@pytest.fixture
def service() -> MockAppService:
    """A mock app service where tenant ACME has the demo project with indexed content."""
    double = MockAppService()
    double.tenant_projects = {"ACME": {"demo"}}
    double.catalog.add(
        "demo",
        "demo/demo-tickets",
        ("scope-demo-tickets",),
        source_id="src_demo_tickets",
        documents=2,
    )
    return double


@pytest.fixture
def client(monkeypatch, service: MockAppService, access: AccessFixture) -> TestClient:
    """A test client of the app, signed in as the default tenant's admin."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app, headers=access.headers("DEFAULT.admin")) as test_client:
        yield test_client


def _session(
    client: TestClient,
    access: AccessFixture,
    tenant: str = "DEFAULT",
    project_id: str | None = None,
) -> str:
    body = {} if project_id is None else {"project_id": project_id}
    response = client.post(
        "/v1/chat/sessions", json=body, headers=access.headers(f"{tenant}.admin")
    )
    assert response.status_code == 201
    payload = response.json()
    assert payload["session_id"].startswith("ses_")
    return payload["session_id"]


def test_a_completion_in_a_session_runs_as_the_sessions_owner_in_its_tenant(
    client: TestClient,
    service: MockAppService,
    access: AccessFixture,
) -> None:
    """The key's user is also the end user."""
    session_id = _session(client, access, "ACME", "demo")

    response = client.post(
        "/v1/chat/completions",
        json={"session_id": session_id, "message": "Explain HarborRAG"},
        headers=access.headers("ACME.admin"),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["answer"].startswith("Two runbooks match")
    assert payload["session_id"] == session_id
    assert "user_id" not in payload
    assert response.headers["cache-control"] == "no-store"
    request = service.chat.requests[0]
    assert request.metadata.tenant_id == "ACME"
    assert request.metadata.user_id == access.store.user_id("ACME.admin")
    assert request.metadata.conversation_id == session_id
    assert service.chat.prompts == [ChatPrompt.DEFAULT]
    assert service.retrieval.request.filters == {"source_scope_id": ["scope-demo-tickets"]}  # type: ignore[union-attr]


def test_chat_completion_rejects_get_to_keep_the_message_out_of_the_url(
    client: TestClient,
) -> None:
    """A GET to chat completions answers 405, so a message never travels in a URL."""
    response = client.get(
        "/v1/chat/completions",
        params={"session_id": "ses_1", "message": "sensitive"},
    )

    assert response.status_code == 405


def test_chat_completion_rejects_unknown_or_cross_tenant_session(
    client: TestClient, access: AccessFixture
) -> None:
    """A completion for an unknown session or another tenant's session answers 404."""
    session_id = _session(client, access, "ACME")

    missing = client.post(
        "/v1/chat/completions",
        json={"session_id": "ses_missing", "message": "Hello"},
        headers=access.headers("ACME.admin"),
    )
    wrong_tenant = client.post(
        "/v1/chat/completions",
        json={"session_id": session_id, "message": "Hello"},
        headers=access.headers("OTHER.admin"),
    )

    assert missing.status_code == 404
    assert wrong_tenant.status_code == 404


def test_chat_completion_requires_a_message(client: TestClient) -> None:
    """A completion without a message answers 422 on the message field."""
    response = client.post("/v1/chat/completions", json={"session_id": "ses_1"})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "message"


def test_chat_completion_rejects_provider_specific_fields(
    client: TestClient, access: AccessFixture
) -> None:
    """A completion that names a model is refused with 422, so clients cannot pick a provider."""
    session_id = _session(client, access)

    response = client.post(
        "/v1/chat/completions",
        json={"session_id": session_id, "message": "Hello", "model": "provider-secret-model"},
    )

    assert response.status_code == 422


def test_chat_completion_rejects_a_malformed_project_id(client: TestClient) -> None:
    """A project ID that is not a valid slug answers 422 on the project_ids item."""
    response = client.post(
        "/v1/chat/completions", json={"message": "Hi", "project_ids": ["../etc"]}
    )

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "project_ids.0"
