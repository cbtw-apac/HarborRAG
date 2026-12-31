"""Per-principal rate limits and the route deadline (Story 2 AC13, requirement 1)."""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import Iterator
from datetime import timedelta
from typing import Annotated

import pytest
from app_test_access import KEY_ENVIRONMENT, AccessFixture
from app_test_fixtures import MockAppService
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import AuthorizedRequest, api_routes, authorize_request
from harborrag_app.api.deadline import enforce_deadline
from harborrag_app.api.rate_limit import LocalRateLimiter, RedisRateLimiter
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations import LocalOperations
from harborrag_app.operations.contract import OPERATIONS, OperationSpec, RouteAccess, RouteClass
from harborrag_core.base import utc_now
from harborrag_core.domain.project import Project
from harborrag_core.schemas.ids import ApiKeyId, TenantId
from harborrag_core.security.access_admin import AuditActor, KeyIssue
from harborrag_core.security.access_rules import Action
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.grants import Caller, CallerKind
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.testing.connection_fakes import connection_world

pytestmark = pytest.mark.unit


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class _App(MockAppService):
    def __init__(self) -> None:
        super().__init__()
        world = connection_world(
            [Project(id="demo", name="DEMO", collection="demo", tenant_id="DEFAULT")]
        )
        self.connection_service = world.service
        self.project_service = ProjectService(
            control_plane=lambda: world.control_plane,
            runs=world.service._runs,
            connections=world.service,
        )


@pytest.fixture
def clock() -> _Clock:
    """A clock the test moves by hand."""
    return _Clock()


@pytest.fixture
def service() -> _App:
    """A mock app service with a demo project of the default tenant."""
    return _App()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, service: _App, clock: _Clock) -> Iterator[TestClient]:
    """A test client with a rate limit of 10 calls, 2 for chat, on the test clock."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    settings = ApiSettings(http_rate_default=10, http_rate_chat=2)
    app = create_fastapi_app(settings)
    with TestClient(app) as test_client:
        app.state.rate_limiter = LocalRateLimiter(clock=clock)
        yield test_client


def test_calls_over_the_default_limit_are_refused_until_the_window_moves(
    client: TestClient, clock: _Clock, access: AccessFixture
) -> None:
    """The eleventh call in a window answers 429 with Retry-After, and works once it moves."""
    editor = access.headers("DEFAULT.ingestor")
    responses = [client.get("/v1/admin/connections", headers=editor) for _ in range(11)]

    assert [response.status_code for response in responses[:10]] == [200] * 10
    refused = responses[10]
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "rate_limited"
    retry_after = int(refused.headers["retry-after"])
    assert retry_after >= 1

    clock.now += retry_after
    assert client.get("/v1/admin/connections", headers=editor).status_code == 200


def test_the_chat_bucket_is_separate_and_per_principal(
    client: TestClient, access: AccessFixture
) -> None:
    """Kills a rate key that drops the principal: the second caller's chat would be 429."""
    reader = access.headers("DEFAULT.reader")
    chat = [
        client.post("/v1/chat/completions", headers=reader, json={"message": "hi"})
        for _ in range(3)
    ]
    other = client.post(
        "/v1/chat/completions", headers=access.headers("DEFAULT.admin"), json={"message": "hi"}
    )

    assert [response.status_code for response in chat] == [200, 200, 429]
    assert client.get("/v1/me", headers=reader).status_code == 200
    assert other.status_code == 200


def test_two_keys_of_one_caller_share_one_window(client: TestClient, access: AccessFixture) -> None:
    """Kills a rate key built from the key ID: each key would get its own 10 calls."""
    new_key = generate_key(KEY_ENVIRONMENT)
    owner = Caller(CallerKind.USER, access.store.user_id("DEFAULT.reader"), TenantId("DEFAULT"))
    issue = KeyIssue(
        ApiKeyId(new_key.key_id),
        owner,
        "second-key",
        KEY_ENVIRONMENT,
        utc_now() + timedelta(days=1),
        new_key.secret_hash,
    )
    asyncio.run(access.store.apply(issue, actor=AuditActor.system("test"), at=utc_now()))
    first = access.headers("DEFAULT.reader")
    second = {"Authorization": f"Bearer {new_key.raw_key}"}

    statuses = [
        client.get("/v1/me", headers=first if call % 2 == 0 else second).status_code
        for call in range(11)
    ]

    assert statuses == [200] * 10 + [429]


def test_probes_are_never_limited(client: TestClient) -> None:
    """The healthz probe is never rate limited."""
    assert {client.get("/healthz").status_code for _ in range(100)} == {200}


def test_a_refused_credential_is_not_charged(client: TestClient, access: AccessFixture) -> None:
    """Calls refused with 403 do not use up the credential's rate limit."""
    reader = access.headers("DEFAULT.reader")
    for _ in range(20):
        assert client.get("/v1/admin/connections", headers=reader).status_code == 403

    assert client.get("/v1/me", headers=reader).status_code == 200


def test_a_call_is_charged_once_whatever_guards_it_passes(
    client: TestClient, access: AccessFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that passes two authorization guards is charged to the rate limit once."""
    monkeypatch.setitem(
        OPERATIONS,  # type: ignore[arg-type]  # the registry is a dict behind a Mapping type
        "two_guards",
        OperationSpec(RouteAccess(RouteClass.ADMIN, Action.RUN_INGESTION)),
    )
    guarded = APIRouter(dependencies=[Depends(authorize_request)])

    @guarded.get("/v1/test/two-guards")
    async def two_guards(
        again: Annotated[AuthorizedRequest, Depends(authorize_request, use_cache=False)],
    ) -> dict[str, bool]:
        return {"ok": True}

    client.app.include_router(guarded)  # type: ignore[attr-defined]
    editor = access.headers("DEFAULT.ingestor")

    statuses = [client.get("/v1/test/two-guards", headers=editor).status_code for _ in range(10)]

    assert statuses == [200] * 10


def test_a_limiter_outage_lets_calls_through(client: TestClient, access: AccessFixture) -> None:
    """When the rate limiter itself fails, calls are let through rather than refused."""

    class _Down:
        async def acquire(self, key: str, limit: int) -> float | None:
            raise ConnectionError("redis is down")

        async def aclose(self) -> None:
            return None

    client.app.state.rate_limiter = _Down()  # type: ignore[attr-defined]

    editor = access.headers("DEFAULT.ingestor")
    assert client.get("/v1/admin/connections", headers=editor).status_code == 200


def test_a_handler_past_its_deadline_is_504(
    client: TestClient, service: _App, monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> None:
    """A handler that outlives the request deadline answers 504 deadline_exceeded."""

    async def slow(**_: object) -> tuple[list[object], None]:
        await asyncio.sleep(1)
        return [], None

    monkeypatch.setattr(service.project_service, "list_page", slow)
    client.app.state.settings.api_request_timeout_seconds = 0.05  # type: ignore[attr-defined]

    response = client.get("/v1/admin/projects", headers=access.headers("DEFAULT.admin"))

    assert response.status_code == 504
    assert response.json()["error"]["code"] == "deadline_exceeded"


class _ConnectTimeoutError(TimeoutError):
    """The driver's own timeout for a database that accepts a connection and stays silent."""

    __module__ = "asyncpg.connect_utils"


@pytest.mark.parametrize(
    ("operation", "path"),
    [("list_projects", "/v1/admin/projects"), ("list_ingestions", "/v1/admin/ingestions")],
    ids=["plain", "capacity-limited"],
)
def test_a_dependencys_own_timeout_is_not_the_deadline(
    client: TestClient,
    access: AccessFixture,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    path: str,
) -> None:
    """A database that never answers is a 503 that names it, not the server's deadline.

    Mutant killed: every ``TimeoutError`` of a handler reported as the deadline, which
    sends the operator to the API instead of the database.
    """

    async def silent(*_: object, **__: object) -> None:
        raise _ConnectTimeoutError

    monkeypatch.setattr(LocalOperations, operation, silent)
    quiet = TestClient(client.app, raise_server_exceptions=False)

    response = quiet.get(path, headers=access.headers("DEFAULT.admin"))

    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (503, "dependency_unavailable")
    assert error["details"] == {"dependency": "postgres"}


def test_every_v1_route_runs_under_the_deadline(client: TestClient) -> None:
    """Every v1 route has the deadline dependency in its dependency tree."""

    def calls(dependant: object) -> set[object]:
        found = {dependant.call}  # type: ignore[attr-defined]
        for child in dependant.dependencies:  # type: ignore[attr-defined]
            found |= calls(child)
        return found

    routes = [
        route
        for route in api_routes(client.app.routes)
        if route.path.startswith("/v1/")  # type: ignore[attr-defined]
    ]

    assert len(routes) >= 20
    assert all(enforce_deadline in calls(route.dependant) for route in routes)


def test_the_local_window_slides() -> None:
    """The local limiter's window slides, so a call is admitted again as old calls age out."""
    clock = _Clock()
    limiter = LocalRateLimiter(clock=clock)

    async def scenario() -> list[float | None]:
        first = await limiter.acquire("k", 2)
        clock.now += 0.6
        second = await limiter.acquire("k", 2)
        clock.now += 0.3
        third = await limiter.acquire("k", 2)
        clock.now += 0.2
        fourth = await limiter.acquire("k", 2)
        return [first, second, third, fourth]

    first, second, third, fourth = asyncio.run(scenario())

    assert first is None and second is None and fourth is None
    assert third == pytest.approx(0.1)


def _redis_url() -> str | None:
    """Return the Redis ``HARBORRAG_TEST_REDIS_URL`` names, or ``None`` without a reachable one.

    There is no default address, because the test writes to the Redis it is given.
    """
    url = os.environ.get("HARBORRAG_TEST_REDIS_URL", "").strip()
    if not url:
        return None
    host, port = url.removeprefix("redis://").split("/")[0].split(":")
    try:
        socket.create_connection((host, int(port)), timeout=0.5).close()
    except OSError:
        return None
    return url


def test_no_redis_is_contacted_when_none_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kills the mutant where an unset variable falls back to a Redis on this machine."""
    contacted: list[object] = []

    def refused(address: object, timeout: float) -> None:
        contacted.append(address)
        raise OSError

    monkeypatch.delenv("HARBORRAG_TEST_REDIS_URL", raising=False)
    monkeypatch.setattr(socket, "create_connection", refused)

    assert _redis_url() is None
    assert contacted == []


def test_the_redis_window_matches_the_local_one() -> None:
    """The Redis limiter admits and refuses the same calls as the local one."""
    url = _redis_url()
    if url is None:
        pytest.skip("HARBORRAG_TEST_REDIS_URL names no reachable Redis")
    from redis.asyncio import Redis

    async def scenario() -> list[float | None]:
        limiter = RedisRateLimiter(Redis.from_url(url), key_prefix=f"test-{os.getpid()}")
        try:
            return [await limiter.acquire("k", 2) for _ in range(3)]
        finally:
            await limiter.aclose()

    first, second, third = asyncio.run(scenario())

    assert first is None and second is None
    assert third is not None and 0 < third <= 1
