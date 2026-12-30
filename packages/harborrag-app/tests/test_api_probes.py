"""``/healthz`` and ``/readyz``: unauthenticated probes outside the error envelope."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations.readiness import (
    ReadinessChecks,
    build_readiness_checks,
    http_ready,
    postgres_answers,
    redis_answers,
)
from harborrag_runtime.config.settings import RuntimeSettings

_DEPENDENCIES = ("postgres", "redis", "temporal", "qdrant", "graph")


def _settings() -> ApiSettings:
    return ApiSettings()


def _constant(calls: list[str], name: str, *, result: bool) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        calls.append(name)
        return result

    return check


def _checks(failing: frozenset[str] = frozenset()) -> tuple[ReadinessChecks, list[str]]:
    calls: list[str] = []
    checks = {name: _constant(calls, name, result=name not in failing) for name in _DEPENDENCIES}
    return ReadinessChecks(checks, ttl_seconds=5.0), calls


def test_healthz_answers_without_a_token_or_dependency_calls() -> None:
    """The healthz probe answers ok with no token and makes no dependency call."""
    app = create_fastapi_app(_settings())
    readiness, calls = _checks()
    with TestClient(app) as client:
        app.state.readiness = readiness
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert calls == []


@pytest.mark.parametrize("authorization", [None, "Bearer not-a-token"])
def test_readyz_reports_every_check_whatever_the_token(authorization: str | None) -> None:
    """The readyz probe answers 200 with every check ok, whatever the token."""
    app = create_fastapi_app(_settings())
    readiness, _ = _checks()
    headers = {"Authorization": authorization} if authorization else {}
    with TestClient(app) as client:
        app.state.readiness = readiness
        response = client.get("/readyz", headers=headers)

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": dict.fromkeys(_DEPENDENCIES, "ok"),
    }


def test_readyz_is_503_with_the_same_body_when_a_check_fails() -> None:
    """When a check fails, readyz answers 503 with the same body and that check as fail."""
    app = create_fastapi_app(_settings())
    readiness, _ = _checks(failing=frozenset({"temporal"}))
    with TestClient(app) as client:
        app.state.readiness = readiness
        response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {**dict.fromkeys(_DEPENDENCIES, "ok"), "temporal": "fail"},
    }


def test_readiness_reuses_a_report_until_it_expires() -> None:
    """A readiness report is reused until its time-to-live passes, then the checks run again."""
    now = [100.0]
    calls: list[str] = []
    readiness = ReadinessChecks(
        {"postgres": _constant(calls, "postgres", result=True)},
        ttl_seconds=5.0,
        clock=lambda: now[0],
    )

    async def scenario() -> None:
        await readiness.report()
        now[0] += 4.9
        await readiness.report()
        now[0] += 0.2
        await readiness.report()

    asyncio.run(scenario())

    assert calls == ["postgres", "postgres"]


def test_readiness_marks_a_slow_or_broken_check_as_failed() -> None:
    """A check that times out or raises is reported as fail rather than breaking the report."""

    async def slow() -> bool:
        await asyncio.sleep(1)
        return True

    async def broken() -> bool:
        raise ConnectionRefusedError

    readiness = ReadinessChecks({"slow": slow, "broken": broken}, timeout_seconds=0.05)

    assert asyncio.run(readiness.report()) == {"slow": "fail", "broken": "fail"}


async def _serve(reply: bytes) -> tuple[asyncio.AbstractServer, int, list[bytes]]:
    received: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.read(64))
        writer.write(reply)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], received


@pytest.mark.parametrize(("reply", "ready"), [(b"N", True), (b"S", True), (b"E", False)])
def test_postgres_probe_sends_an_ssl_request(reply: bytes, *, ready: bool) -> None:
    """The Postgres probe sends an SSL request and treats an S or N reply as ready."""

    async def scenario() -> tuple[bool, list[bytes]]:
        server, port, received = await _serve(reply)
        async with server:
            return await postgres_answers("127.0.0.1", port), received

    answered, received = asyncio.run(scenario())

    assert answered is ready
    assert received == [b"\x00\x00\x00\x08\x04\xd2\x16\x2f"]


@pytest.mark.parametrize(
    ("reply", "ready"),
    [(b"+PONG\r\n", True), (b"-NOAUTH Authentication required.\r\n", True), (b"-ERR\r\n", False)],
)
def test_redis_probe_pings(reply: bytes, *, ready: bool) -> None:
    """The Redis probe pings and treats PONG or an auth-required reply as ready."""

    async def scenario() -> bool:
        server, port, _ = await _serve(reply)
        async with server:
            return await redis_answers(f"redis://127.0.0.1:{port}/1")

    assert asyncio.run(scenario()) is ready


@pytest.mark.parametrize(
    ("reply", "ready"),
    [(b"HTTP/1.1 200 OK\r\n\r\n", True), (b"HTTP/1.1 503 Service Unavailable\r\n\r\n", False)],
)
def test_http_probe_reads_the_status_line(reply: bytes, *, ready: bool) -> None:
    """The HTTP probe requests the readiness path and treats a 200 as ready, 503 as not."""

    async def scenario() -> tuple[bool, list[bytes]]:
        server, port, received = await _serve(reply)
        async with server:
            return await http_ready(f"http://127.0.0.1:{port}/readyz"), received

    answered, received = asyncio.run(scenario())

    assert answered is ready
    assert received[0].startswith(b"GET /readyz HTTP/1.1\r\n")


def test_probes_report_an_unreachable_dependency_as_down() -> None:
    """With nothing listening, the Postgres, Redis and HTTP probes all report not ready."""

    async def scenario() -> tuple[bool, bool, bool]:
        server, port, _ = await _serve(b"")
        server.close()
        await server.wait_closed()
        return (
            await postgres_answers("127.0.0.1", port),
            await redis_answers(f"redis://127.0.0.1:{port}"),
            await http_ready(f"http://127.0.0.1:{port}/readyz"),
        )

    assert asyncio.run(scenario()) == (False, False, False)


def test_checks_cover_the_configured_dependencies() -> None:
    """Readiness checks cover Postgres, Redis, Temporal, Qdrant and the graph when configured."""
    runtime = RuntimeSettings(
        control_db_url=SecretStr("postgresql+asyncpg://u:p@db:5432/harborrag"),
        redis_url=SecretStr("redis://cache:6379/0"),
        redis_allow_insecure_remote=True,
    )

    checks = build_readiness_checks(runtime, capacity_redis_url=None, temporal=lambda: _true())

    assert set(checks) == set(_DEPENDENCIES)


@pytest.mark.parametrize(
    ("control", "access", "checked"),
    [
        ("postgresql+asyncpg://o:p@db/h", "postgresql+asyncpg://r:q@replica/h", True),
        ("postgresql+asyncpg://o:p@db/h", "postgresql+asyncpg://r:q@db:6432/h", True),
        ("postgresql+asyncpg://o:p@db/h", "postgresql+asyncpg://r:q@DB:5432/h", False),
        ("postgresql+asyncpg://o:p@db/h", None, False),
        ("sqlite+aiosqlite:///./control.db", "postgresql+asyncpg://r:q@db/h", True),
        ("postgresql+asyncpg://o:p@db/h", "sqlite+aiosqlite:///./control.db", False),
        ("postgresql+asyncpg://o:p/1@db/h", "postgresql+asyncpg://r:q#1@replica/h", True),
    ],
    ids=[
        "another-host",
        "another-port",
        "same-server",
        "no-access-login",
        "only-access-is-postgres",
        "access-is-sqlite",
        "marks-in-the-passwords",
    ],
)
def test_the_access_database_has_its_own_check_on_another_server(
    control: str, access: str | None, checked: bool
) -> None:
    """The access login's server is checked when it is not the control database's.

    Mutant killed: the access URL left out, so an API that can check no key says it is
    ready. The URLs are read as the driver reads them, which accepts ``/`` in a password.
    """
    runtime = RuntimeSettings(
        control_db_url=SecretStr(control),
        access_db_url=None if access is None else SecretStr(access),
    )

    checks = build_readiness_checks(runtime, capacity_redis_url=None, temporal=lambda: _true())

    assert ("access" in checks) is checked
    assert ("postgres" in checks) is control.startswith("postgresql")


def test_a_silent_access_server_makes_the_report_fail_without_naming_it() -> None:
    """The report says that ``access`` fails, and neither its host nor its login."""

    async def scenario() -> dict[str, str]:
        control, control_port, _ = await _serve(b"N")
        silent, silent_port, _ = await _serve(b"")
        silent.close()
        await silent.wait_closed()
        runtime = RuntimeSettings(
            control_db_url=SecretStr(f"postgresql+asyncpg://o:p@127.0.0.1:{control_port}/h"),
            access_db_url=SecretStr(f"postgresql+asyncpg://r:q@127.0.0.1:{silent_port}/h"),
            vector_provider="memory",
            graph_provider="memory",
        )
        async with control:
            checks = build_readiness_checks(
                runtime, capacity_redis_url=None, temporal=lambda: _true()
            )
            return await ReadinessChecks(checks).report()

    assert asyncio.run(scenario()) == {"postgres": "ok", "access": "fail", "temporal": "ok"}


@pytest.mark.parametrize(
    "url", ["nonsense", "postgresql+asyncpg://o:p@db:port/h"], ids=["no-url", "bad-port"]
)
def test_a_url_nothing_can_connect_to_gets_no_check(url: str) -> None:
    """``harborrag doctor`` still runs its other checks, and reports the URL by its setting."""
    runtime = RuntimeSettings(control_db_url=SecretStr(url), access_db_url=SecretStr(url))

    checks = build_readiness_checks(runtime, capacity_redis_url=None, temporal=lambda: _true())

    assert set(checks) == {"temporal", "qdrant", "graph"}


def test_the_capacity_redis_alone_adds_the_redis_check() -> None:
    """A capacity Redis URL alone adds the Redis check even when the runtime has no Redis."""
    runtime = RuntimeSettings(control_db_url=SecretStr("sqlite+aiosqlite:///./control.db"))

    checks = build_readiness_checks(
        runtime, capacity_redis_url=SecretStr("redis://cache:6379/0"), temporal=lambda: _true()
    )

    assert set(checks) == {"redis", "temporal", "qdrant", "graph"}


def test_checks_leave_out_postgres_and_redis_when_not_configured() -> None:
    """With SQLite and no Redis, the checks are only Temporal, Qdrant and the graph."""
    runtime = RuntimeSettings(control_db_url=SecretStr("sqlite+aiosqlite:///./control.db"))

    checks = build_readiness_checks(runtime, capacity_redis_url=None, temporal=lambda: _true())

    assert set(checks) == {"temporal", "qdrant", "graph"}


async def _true() -> bool:
    return True


def test_checks_leave_out_stores_served_by_other_providers() -> None:
    """With in-memory vector and graph providers, only the Temporal check remains."""
    runtime = RuntimeSettings(
        control_db_url=SecretStr("sqlite+aiosqlite:///./control.db"),
        vector_provider="memory",
        graph_provider="memory",
    )

    checks = build_readiness_checks(runtime, capacity_redis_url=None, temporal=lambda: _true())

    assert set(checks) == {"temporal"}


def test_a_slow_lookup_cannot_fail_a_healthy_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow failing DNS lookup for another host does not fail a healthy dependency's probe."""
    import socket
    import time
    from concurrent.futures import ThreadPoolExecutor

    resolve = socket.getaddrinfo

    def lookup(host: str, *args: object, **kwargs: object) -> object:
        if host.startswith("missing-"):
            time.sleep(1.0)
            raise socket.gaierror("no such host")
        return resolve(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    async def scenario() -> dict[str, str]:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        server, port, _ = await _serve(b"+PONG\r\n")
        async with server:
            checks = ReadinessChecks(
                {
                    **{
                        f"missing{index}": (
                            lambda index=index: redis_answers(f"redis://missing-{index}:6379")
                        )
                        for index in range(3)
                    },
                    "redis": lambda: redis_answers(f"redis://localhost:{port}"),
                },
                timeout_seconds=0.5,
            )
            return await checks.report()

    report = asyncio.run(scenario())

    assert report["redis"] == "ok"
    assert {report[f"missing{index}"] for index in range(3)} == {"fail"}


def test_a_host_is_reached_on_its_next_address_when_the_first_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe tries a host's next address when the first one refuses the connection."""
    import socket

    resolve = socket.getaddrinfo

    def lookup(host: str, port: int, *args: object, **kwargs: object) -> object:
        if host == "dual-stack":
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            ]
        return resolve(host, port, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    async def scenario() -> bool:
        server, port, _ = await _serve(b"+PONG\r\n")
        async with server:
            return await redis_answers(f"redis://dual-stack:{port}")

    assert asyncio.run(scenario())
