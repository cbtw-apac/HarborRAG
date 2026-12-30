"""API settings keep secrets out of errors and default to safe values."""

from __future__ import annotations

import pytest
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from pydantic import ValidationError

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings

pytestmark = pytest.mark.unit

_REDIS_PASSWORD = "redis-password-for-tests-Tail-9c1d"
_SECRET_TAIL = _REDIS_PASSWORD[-4:]


def test_failed_settings_check_keeps_the_redis_password_out_of_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kills hidden inputs turned off, and a transport check that echoes the Redis URL."""
    monkeypatch.setenv(
        "HARBORRAG_API_CAPACITY_REDIS_URL", f"redis://:{_REDIS_PASSWORD}@redis.internal:6379/1"
    )

    with pytest.raises(ValidationError) as caught:
        ApiSettings()

    message = str(caught.value)
    assert "HARBORRAG_API_CAPACITY_REDIS_URL" in message
    assert "input_value" not in message
    assert _SECRET_TAIL not in message


def test_the_api_binds_to_loopback_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kills a default host that listens on every interface."""
    monkeypatch.delenv("HARBORRAG_HOST", raising=False)

    assert ApiSettings().host == "127.0.0.1"


@pytest.mark.parametrize("token", ["", "   "])
def test_blank_scrape_token_is_no_token(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    """A blank metrics scrape token in the environment loads as no token."""
    monkeypatch.setenv("HARBORRAG_METRICS_SCRAPE_TOKEN", token)

    assert ApiSettings().metrics_scrape_token is None


@pytest.mark.parametrize("authorization", ["Bearer ", "Bearer", "Bearer    "])
def test_blank_scrape_token_refuses_an_empty_bearer(
    monkeypatch: pytest.MonkeyPatch, authorization: str
) -> None:
    """With a blank scrape token, an empty Bearer credential on the ops port still answers 401."""
    monkeypatch.setenv("HARBORRAG_METRICS_SCRAPE_TOKEN", "")
    monkeypatch.setattr(api_app, "select_app_service", lambda: (MockAppService(), "test"))
    settings = ApiSettings(ops_port=9465)

    with TestClient(create_fastapi_app(settings)) as client:
        response = client.get(
            "http://testserver:9465/metrics", headers={"Authorization": authorization}
        )

    assert response.status_code == 401
