"""``/metrics`` answers only on the ops port, only to the scrape token (Story 2 AC16)."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.serve import bind_sockets
from harborrag_app.api.settings import ApiSettings
from harborrag_core.domain.schedule import ScheduleSlot
from harborrag_runtime.observability.schedule_metrics import SCHEDULE_SLOT_METRICS

_SCRAPE = "scrape-token-0123456789abcdef"
_OPS = "http://testserver:9465"


def _settings(**overrides: object) -> ApiSettings:
    values: dict[str, object] = {
        "ops_port": 9465,
        "metrics_scrape_token": SecretStr(_SCRAPE),
        **overrides,
    }
    return ApiSettings(**values)  # type: ignore[arg-type]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A test client of the app with an ops port and a scrape token configured."""
    service = MockAppService()
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    with TestClient(create_fastapi_app(_settings())) as test_client:
        yield test_client


@pytest.mark.parametrize("credential", [None, "api-key", "wrong"], ids=["none", "api-key", "bad"])
def test_the_ops_port_wants_the_scrape_token(
    client: TestClient, access: AccessFixture, credential: str | None
) -> None:
    """The ops port answers 401 to a missing, wrong or API-key credential."""
    tokens = {"api-key": access.keys["acme.admin"], "wrong": "wrong"}
    headers = {} if credential is None else {"Authorization": f"Bearer {tokens[credential]}"}

    response = client.get(f"{_OPS}/metrics", headers=headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert response.json()["error"]["code"] == "unauthenticated"
    assert response.json()["error"]["trace_id"] == response.headers["x-trace-id"]


def test_the_scrape_token_reads_the_metrics(client: TestClient) -> None:
    """The scrape token reads Prometheus metrics, including the route-templated request counter."""
    client.get("/v1/admin/ingestions/ing_1")

    response = client.get(f"{_OPS}/metrics", headers={"Authorization": f"Bearer {_SCRAPE}"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
    assert "# TYPE harborrag_api_http_requests_total counter" in response.text
    assert 'route="/v1/admin/ingestions/{ingestion_id}"' in response.text
    assert "harborrag_api_info" in response.text
    assert "process_resident_memory_bytes" in response.text


def test_the_metrics_count_schedule_slots_by_outcome_and_reason(client: TestClient) -> None:
    """The metrics count schedule slots labelled by outcome and reason."""
    SCHEDULE_SLOT_METRICS.record(
        ScheduleSlot(due_at=datetime.now(UTC), outcome="skipped", reason="already_running")
    )

    response = client.get(f"{_OPS}/metrics", headers={"Authorization": f"Bearer {_SCRAPE}"})

    assert "# TYPE harborrag_schedule_slots_total counter" in response.text
    assert (
        'harborrag_schedule_slots_total{outcome="skipped",reason="already_running"}'
        in response.text
    )


def test_the_public_port_has_no_metrics(client: TestClient) -> None:
    """The public port answers 404 for the metrics path, even with the scrape token."""
    response = client.get("/metrics", headers={"Authorization": f"Bearer {_SCRAPE}"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize("path", ["/healthz", "/v1/me", "/docs"])
def test_the_ops_port_serves_nothing_else(client: TestClient, path: str) -> None:
    """The ops port answers 404 for every path except the metrics."""
    response = client.get(f"{_OPS}{path}", headers={"Authorization": f"Bearer {_SCRAPE}"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_without_an_ops_port_no_port_serves_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no ops port configured, the metrics path answers 404 on the public port."""
    service = MockAppService()
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    with TestClient(create_fastapi_app(_settings(ops_port=None))) as test_client:
        response = test_client.get(
            f"{_OPS}/metrics", headers={"Authorization": f"Bearer {_SCRAPE}"}
        )

    assert response.status_code == 404


def test_without_a_scrape_token_the_ops_port_refuses_everyone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no scrape token configured, the ops port answers 401 even to an empty Bearer."""
    service = MockAppService()
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    with TestClient(create_fastapi_app(_settings(metrics_scrape_token=None))) as test_client:
        response = test_client.get(f"{_OPS}/metrics", headers={"Authorization": "Bearer "})

    assert response.status_code == 401


def test_the_ops_port_must_differ_from_the_public_port() -> None:
    """Settings with the same public and ops port fail validation naming HARBORRAG_OPS_PORT."""
    with pytest.raises(ValidationError, match="HARBORRAG_OPS_PORT"):
        ApiSettings(port=8000, ops_port=8000)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_the_launcher_listens_on_both_ports() -> None:
    """With an ops port set, the launcher binds sockets for both the public and the ops port."""
    public, ops = _free_port(), _free_port()

    sockets = bind_sockets(ApiSettings(host="127.0.0.1", port=public, ops_port=ops))
    try:
        assert sorted(sock.getsockname()[1] for sock in sockets) == sorted([public, ops])
    finally:
        for sock in sockets:
            sock.close()


def test_the_launcher_listens_on_the_public_port_alone_without_an_ops_port() -> None:
    """With no ops port, the launcher binds only the public port."""
    public = _free_port()

    sockets = bind_sockets(ApiSettings(host="127.0.0.1", port=public, ops_port=None))
    try:
        assert [sock.getsockname()[1] for sock in sockets] == [public]
    finally:
        for sock in sockets:
            sock.close()
