"""What the app's lifespan opens, lends and closes, and which settings its probes read.

Apps come from ``create_fastapi_app``, with the app service and the access resources the
lifespan selects replaced by recording doubles. Each test names the mutant it kills.
"""

from __future__ import annotations

import logging
import socket
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from pydantic import SecretStr

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_engine.security.access_service import AccessService
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.graybox, pytest.mark.acl]


@dataclass
class _RecordingResources:
    """Access resources that record what happens to them and can refuse to start.

    Attributes:
        service: The access service the lifespan serves and lends.
        events: Shared log the resources and the app service append to, in order.
        refuse: Whether ``start`` refuses the access login.
    """

    service: AccessService
    events: list[str] = field(default_factory=list)
    refuse: bool = False

    async def start(self) -> None:
        """Record the login check, then refuse the login when told to."""
        self.events.append("access started")
        if self.refuse:
            raise HarborConfigurationError("HARBORRAG_ACCESS_DB_URL names a login that can write")

    async def aclose(self) -> None:
        """Record that the pool was closed."""
        self.events.append("access closed")


class _RecordingApp(MockAppService):
    """The app service double, recording what it is lent and when it closes."""

    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events
        self.lent: list[AccessService] = []

    def lend_access(self, access: AccessService) -> None:
        """Keep the access service the lifespan lends."""
        self.events.append("access lent")
        self.lent.append(access)

    async def aclose(self) -> None:
        """Record that the app service was closed."""
        self.events.append("app closed")


def _serve(
    monkeypatch: pytest.MonkeyPatch, resources: _RecordingResources
) -> tuple[TestClient, _RecordingApp]:
    """Return a client of an app over ``resources``, and the app service it composes."""
    service = _RecordingApp(resources.events)
    monkeypatch.setattr(api_app, "select_access_resources", lambda: resources)
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    return TestClient(create_fastapi_app(ApiSettings())), service


def test_lifespan_refuses_to_start_when_the_access_login_is_refused(
    access: AccessFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused login stops the start-up and closes both services, lending nothing.

    Mutants killed: ``start`` never awaited, which skips the access login's write check; the
    service lent before the check.
    """
    client, _ = _serve(monkeypatch, resources := _RecordingResources(access.service, refuse=True))

    with pytest.raises(HarborConfigurationError), client:
        pass

    assert resources.events == ["access started", "app closed", "access closed"]


def test_lifespan_lends_its_access_service_and_closes_the_borrower_first(
    access: AccessFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app service searches with the key check's access service, and closes before its pool.

    Mutants killed: the service never lent, so retrieval opens a second access pool; the
    access pool closed while the app service still reads through it; the pool left open.
    """
    client, service = _serve(monkeypatch, resources := _RecordingResources(access.service))

    with client:
        assert client.get("/v1/me", headers=access.headers("DEFAULT.reader")).status_code == 200
        assert service.lent == [access.service]
        assert resources.events == ["access started", "access lent"]

    assert resources.events == ["access started", "access lent", "app closed", "access closed"]


_HOOKS = (
    "start_config_provider",
    "import_connectors_once",
    "seed_settings_once",
    "recover_pending_submissions",
    "sync_ingestion_progress",
    "recover_pending_control_plane_effects",
    "sync_declared_schedules",
    "run_schedule_slots",
    "resume_connection_removals",
    "source_freshness",
    "aclose",
)


def _recorded(
    hook: Callable[..., Awaitable[object]], calls: list[str]
) -> Callable[..., Awaitable[object]]:
    """Wrap a method of the app service so that each call leaves its name in ``calls``."""

    async def record(*args: object, **kwargs: object) -> object:
        calls.append(hook.__name__)
        return await hook(*args, **kwargs)

    return record


def test_lifespan_calls_every_hook_and_accepts_one_that_does_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The double answers each hook with the base class's default, and nothing fails.

    Mutants killed: a loop that is never started, which leaves interrupted removals or due
    schedules without a word; a hook without a default, or a default that a loop cannot take.
    """
    service, calls = MockAppService(), list[str]()
    for hook in _HOOKS:
        monkeypatch.setattr(service, hook, _recorded(getattr(service, hook), calls))
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))

    with (
        caplog.at_level(logging.WARNING, logger="harborrag.app.api.app"),
        TestClient(create_fastapi_app(ApiSettings())) as client,
    ):
        assert client.get("/healthz").status_code == 200

    assert calls[:3] == list(_HOOKS[:3])
    assert set(calls) == set(_HOOKS)
    assert calls[-1] == "aclose"
    assert [record.getMessage() for record in caplog.records] == []


def test_lifespan_migrates_the_database_before_it_refuses_a_missing_access_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an access login the app service is still composed, then closed.

    Composition runs the migrations, and one of them creates the read-only role the upgrade
    guide tells the operator to enable and name in the missing setting. Mutant killed: the
    access setting read first, which leaves the operator no role to enable.
    """
    events: list[str] = []

    def compose() -> tuple[MockAppService, str]:
        events.append("app composed")
        return _RecordingApp(events), "test"

    def refuse() -> None:
        raise HarborConfigurationError("HARBORRAG_ACCESS_DB_URL is required")

    monkeypatch.setattr(api_app, "select_access_resources", refuse)
    monkeypatch.setattr(api_app, "select_app_service", compose)

    with pytest.raises(HarborConfigurationError), TestClient(create_fastapi_app(ApiSettings())):
        pass

    assert events == ["app composed", "app closed"]


@contextmanager
def _closed_port() -> Iterator[int]:
    """Hold a port on 127.0.0.1 that refuses every connection, for the block."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        yield int(held.getsockname()[1])


class _PinnedSettings(MockAppService):
    """An app service composed from given settings, whatever the environment says later."""

    def __init__(self, settings: RuntimeSettings) -> None:
        super().__init__()
        self._pinned = settings

    @property
    def runtime_settings(self) -> RuntimeSettings:
        """The settings the service was composed from."""
        return self._pinned


def test_readyz_checks_the_stores_the_app_was_composed_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/readyz`` probes the app's own database, not the one the environment names later.

    Mutant killed: the checks built from a fresh ``RuntimeSettings()``, which names no
    PostgreSQL here and so reports nothing about the app's database being down.
    """
    with _closed_port() as closed:
        composed = RuntimeSettings(
            control_db_url=SecretStr(f"postgresql+asyncpg://u:p@127.0.0.1:{closed}/app"),
            vector_provider="memory",
            graph_provider="memory",
        )
        monkeypatch.setattr(
            api_app, "select_app_service", lambda: (_PinnedSettings(composed), "test")
        )
        with TestClient(create_fastapi_app(ApiSettings())) as client:
            response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["checks"]["postgres"] == "fail"
    assert set(response.json()["checks"]) == {"postgres", "temporal"}
