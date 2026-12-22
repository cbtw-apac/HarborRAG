"""``GET /v1/me`` describes the presented key from the access service, never from the request.

Apps come from ``create_fastapi_app`` with the canary corpus's keys. Each test names the mutant
it kills.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from app_test_access import AccessFixture, access_fixture
from app_test_fixtures import MockAppService
from fastapi import FastAPI
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.contracts.access import CallerSummary
from harborrag_core.ports.conversation import ConversationIdentity
from harborrag_core.schemas.ids import TenantId, new_grant_id
from harborrag_core.security.canary_corpus import PROJECT_A, TENANT_A, TENANT_B, canary_source_id
from harborrag_core.security.grants import Grant, GrantRole, ResourceRef

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TTL_SECONDS = 60


@pytest.fixture
def access() -> AccessFixture:
    """The canary corpus's keys instead of the conftest's tenant role keys."""
    return access_fixture()


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """An app whose lifespan composes the fixture's access service."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (MockAppService(), "test"))
    return create_fastapi_app(ApiSettings())


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client of ``app`` with its lifespan running."""
    with TestClient(app) as test_client:
        yield test_client


def _me(client: TestClient, access: AccessFixture, key_name: str) -> dict[str, object]:
    response = client.get("/v1/me", headers=access.headers(key_name))
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


def test_me_hr_user_shows_user_groups_and_grants(client: TestClient, access: AccessFixture) -> None:
    """Kills: a body built from the principal, or one that lists only the first group's grants."""
    store = access.store

    body = _me(client, access, "hr.user")

    user_id = store.user_id("hr.user")
    hr, recruitment = store.group_id("HR"), store.group_id("Recruitment")
    assert body["user_id"] == user_id
    assert body["principal_id"] == f"user:{user_id}"
    assert body["caller_kind"] == "user"
    assert body["key_id"] == store.key_id("hr.user")
    assert body["tenant_id"] == TENANT_A == "CANARY-TENANT-A"
    assert body["group_ids"] == sorted([hr, recruitment])
    grants = body["grants"]
    assert isinstance(grants, list)
    assert {(grant["group_id"], grant["source_id"]) for grant in grants} == {
        (hr, canary_source_id("employees")),
        (hr, canary_source_id("recruiting")),
        (recruitment, canary_source_id("recruiting")),
    }
    assert all(
        grant["project_id"] == PROJECT_A
        and grant["tenant_id"] == TENANT_A
        and grant["all_tenants"] is False
        and grant["role"] == "reader"
        for grant in grants
    )
    assert body["role"] == "reader"


def test_me_service_key_shows_its_group_and_no_user(
    client: TestClient, access: AccessFixture
) -> None:
    """Kills: a service key reported with its group ID as ``user_id``."""
    store = access.store

    body = _me(client, access, "workflow.service")

    assert body["user_id"] is None
    assert body["caller_kind"] == "service"
    assert body["group_ids"] == [store.group_id("Workflow-Service")]
    grants = body["grants"]
    assert isinstance(grants, list)
    assert [grant["source_id"] for grant in grants] == [canary_source_id("tech")]


@pytest.mark.parametrize(
    ("key_name", "role"), [("acl.admin", "admin"), ("hr.user", "reader"), ("nogroup.user", None)]
)
def test_me_highest_role(
    client: TestClient, access: AccessFixture, key_name: str, role: str | None
) -> None:
    """Kills: a reader default for a caller with no grant, and a role taken from the first grant."""
    body = _me(client, access, key_name)

    assert body["role"] == role
    if role is None:
        assert body["grants"] == []
        assert body["group_ids"] == []


def test_me_body_is_the_core_caller_summary(client: TestClient, access: AccessFixture) -> None:
    """Kills: a transport-local shape that drifts from what the MCP ``whoami`` tool returns."""
    body = _me(client, access, "hr.user")

    assert CallerSummary.model_validate(body).model_dump(mode="json") == body
    assert set(body) == set(CallerSummary.model_fields)


def test_me_group_change_shows_after_the_cache_ttl(
    client: TestClient, access: AccessFixture
) -> None:
    """Kills: a cache that never expires, and a ``/v1/me`` that reads past the cache (H4)."""
    store = access.store
    first = _me(client, access, "hr.user")
    store.remove_member("hr.user", "Recruitment")

    access.monotonic.advance(TTL_SECONDS - 1)
    before = _me(client, access, "hr.user")
    access.monotonic.advance(2)
    after = _me(client, access, "hr.user")

    assert before == first
    assert len(before["group_ids"]) == 2  # type: ignore[arg-type]  # a list in the JSON body
    assert after["group_ids"] == [store.group_id("HR")]
    grants = after["grants"]
    assert isinstance(grants, list)
    assert len(grants) == 2
    assert after["key_id"] == first["key_id"]


def test_me_openapi_body_is_the_caller_summary(app: FastAPI) -> None:
    """Kills: a response model that differs from the core summary, or one with extra fields."""
    document = app.openapi()
    schema = document["paths"]["/v1/me"]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]

    assert schema["$ref"].endswith("/CallerSummary")
    properties = document["components"]["schemas"]["CallerSummary"]["properties"]
    assert set(properties) == set(CallerSummary.model_fields)
    assert len(properties) == 9


@pytest.mark.parametrize("tenant_id", ["%20", "*", "CANARY%20TENANT"])
def test_me_malformed_tenant_of_an_all_tenants_key_is_a_validation_error(
    client: TestClient, access: AccessFixture, tenant_id: str
) -> None:
    """Kills: a blank tenant answered 500, and another malformed one looked up and not found."""
    everywhere = ResourceRef(TenantId(TENANT_B), all_tenants=True)
    access.store.seed_grant(
        Grant(new_grant_id(), access.store.group_id("ACL-Admins"), everywhere, GrantRole.ADMIN)
    )

    response = client.get(f"/v1/me?tenant_id={tenant_id}", headers=access.headers("acl.admin"))

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert [detail["field"] for detail in error["details"]] == ["tenant_id"]
    assert access.store.calls["locate"] == 0


def test_me_rejects_a_missing_key(client: TestClient) -> None:
    """Kills: a ``/v1/me`` that answers without a key."""
    assert client.get("/v1/me").status_code == 401


def test_moved_key_acts_as_its_old_owner_on_me_and_in_chat(
    monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> None:
    """A key moved by migration 0055 shows its old owner and reaches that owner's session.

    The same old owner in another tenant does not reach the session, so a lookup that
    ignored the tenant would fail this test.

    Kills the mutants: ``legacy_owner`` ignored by ``principal_for`` (the session answers
    404), left off ``/v1/me``, or dropped by the key check.
    """
    store = access.store
    store.set_legacy_owner("workflow.service", "user-alex")
    store.set_legacy_owner("tenantb.user", "user-alex")
    service = MockAppService()
    asyncio.run(
        service.conversations.create(
            ConversationIdentity(TENANT_A, "mcp", "ses_moved", "user-alex")
        )
    )
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    body = {"session_id": "ses_moved", "message": "What changed?", "mode": "instant"}

    with TestClient(create_fastapi_app(ApiSettings())) as client:
        me = _me(client, access, "workflow.service")
        answered = client.post(
            "/v1/chat/completions", json=body, headers=access.headers("workflow.service")
        )
        foreign = client.post(
            "/v1/chat/completions", json=body, headers=access.headers("tenantb.user")
        )

    assert me["legacy_owner"] == "user-alex"
    assert me["principal_id"] == f"group:{store.group_id('Workflow-Service')}"
    assert answered.status_code == 200, answered.text
    assert answered.json()["session_id"] == "ses_moved"
    assert foreign.status_code == 404
    assert foreign.json()["error"]["code"] == "not_found"
