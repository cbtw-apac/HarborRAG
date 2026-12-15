"""Cross-tenant isolation for the ingestion task routes.

Split out of test_api_ingestions.py to keep that file under the repo's
file-length gate.
"""

from __future__ import annotations

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings


@pytest.fixture
def service() -> MockAppService:
    """A mock app service with its default ingestion runs."""
    return MockAppService()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/admin/ingestions/ing_1"),
        ("GET", "/v1/admin/ingestions/ing_1/documents"),
        ("POST", "/v1/admin/ingestions/ing_1/pause"),
        ("POST", "/v1/admin/ingestions/ing_1/resume"),
        ("POST", "/v1/admin/ingestions/ing_1/cancel"),
        ("POST", "/v1/admin/ingestions/ing_1/retry-failures"),
    ],
)
def test_cross_tenant_task_ids_are_hidden_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
    service: MockAppService,
    method: str,
    path: str,
    access: AccessFixture,
) -> None:
    """Another tenant's run answers 404 not_found on every ingestion route."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    app = create_fastapi_app(ApiSettings())
    headers = access.headers("acme.admin")

    with TestClient(app) as tenant_client:
        response = tenant_client.request(method, path, headers=headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
