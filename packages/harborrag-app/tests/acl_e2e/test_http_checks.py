"""Regression cases for the HTTP matrix's leak checks and stack outage safeguards."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import asyncpg
import e2e_in_process as in_process
import e2e_postgres
import e2e_stack
import httpx
import pytest
import test_http_leak_matrix as matrix
from e2e_checks import (
    McpSearch,
    assert_outage_response,
    assert_sources,
    record_texts,
    span_texts,
    telemetry_leaks,
)
from e2e_postgres import (
    POSTGRES_START_VARIABLE,
    POSTGRES_STOP_VARIABLE,
    checked_container_id,
    postgres_container,
    restart_retries,
    stack_postgres_stopped,
)
from e2e_stack import MCP_URL_VARIABLE, StackStores, project_environment
from e2e_target import Column, E2eMode, E2eTarget, wait_for
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_HEADERS
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import make_url
from sqlalchemy.exc import DBAPIError

from harborrag_core.security.canary_corpus import CANARY_CORPUS, canary_documents
from harborrag_runtime.observability.export import (
    ENDPOINT_ENV_VAR,
    SDK_DISABLED_ENV_VAR,
    export_enabled,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TECH, NOTE, *_ = canary_documents(CANARY_CORPUS.source("tech"))
ARCH = canary_documents(CANARY_CORPUS.source("arch"))[0]
CONTAINER_ID = "a" * 64
PORTS = json.dumps([{"HostIp": "127.0.0.1", "HostPort": "5433"}])


@pytest.mark.asyncio
async def test_forbidden_response_cannot_expose_an_ordinary_note() -> None:
    """Reject a forbidden note even when the route and error code are correct."""
    target = Mock(spec=E2eTarget, mode=E2eMode.IN_PROCESS)
    response = httpx.Response(403, json={"error": {"code": "forbidden", "message": NOTE.text}})
    with pytest.raises(AssertionError, match="leaked"):
        await matrix._check_cell(target, ("list_users", "plain"), Column.HR, response)


@pytest.mark.asyncio
async def test_rate_burst_overlaps_requests() -> None:
    """A slow transport must receive the entire burst before its first response."""
    started = 0
    all_sent = asyncio.Event()

    async def hold(request: httpx.Request) -> httpx.Response:
        """Answer 404 once the whole burst is in flight, so every request overlaps the others."""
        nonlocal started
        assert request.headers["X-Tenant-Id"] == "tenant"
        started += 1
        if started == matrix.BURST:
            all_sent.set()
        await all_sent.wait()
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(hold), base_url="http://test"
    ) as client:
        async with asyncio.timeout(1):
            statuses = await matrix._statuses(client, "/v1/me", **{"X-Tenant-Id": "tenant"})
    assert statuses == [404] * matrix.BURST


@pytest.mark.asyncio
@pytest.mark.parametrize("suppress_cancellation", [False, True])
async def test_wait_for_enforces_the_deadline_during_a_probe(suppress_cancellation: bool) -> None:
    """Bound a hung call and reject success reported during cancellation."""

    async def hung() -> bool:
        """Never finish; report success when cancelled if ``suppress_cancellation``."""
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if suppress_cancellation:
                return True
            raise
        return False

    async with asyncio.timeout(1):
        with pytest.raises(AssertionError, match="cache expiry did not happen"):
            await wait_for(hung, within=timedelta(milliseconds=20), what="cache expiry")


@pytest.mark.asyncio
async def test_wait_for_preserves_an_independent_timeout() -> None:
    """A timeout raised by the probe itself must keep its original diagnostic."""

    async def broken() -> bool:
        """Fail with a timeout of the probe's own, not the wait's."""
        raise TimeoutError("connection failed")

    with pytest.raises(TimeoutError, match="connection failed"):
        await wait_for(broken, within=timedelta(seconds=1), what="cache expiry")


@pytest.mark.parametrize("text", ["CANARY-TECH", NOTE.text])
@pytest.mark.parametrize("cached", [True, False])
def test_503_never_exposes_content(text: str, cached: bool) -> None:
    """Detect leaked error details both during and after the cache lifetime."""
    body = {
        "error": {"code": "dependency_unavailable", "message": "outage", "details": {"text": text}}
    }
    with pytest.raises(AssertionError, match="exposed"):
        assert_outage_response(httpx.Response(503, json=body), where="search", allow_cached=cached)


@pytest.mark.parametrize("text", [TECH.text, NOTE.text])
def test_mcp_unavailable_prefix_cannot_hide_a_leak(text: str) -> None:
    """Inspect tool output even when its error prefix is correct."""
    with pytest.raises(AssertionError, match="exposed"):
        McpSearch(True, f"unavailable: {text}", None).assert_unavailable()


def test_mcp_search_must_transition_between_working_and_unavailable() -> None:
    """An always-unavailable endpoint or an empty fallback cannot prove recovery."""
    outage = McpSearch(True, "unavailable: permissions", None)
    outage.assert_unavailable()
    assert not outage.healthy_for("eng.user")
    empty = McpSearch(False, "", {"ok": True, "results": []})
    assert empty.healthy_for("nogroup.user")
    assert not empty.healthy_for("eng.user")
    hits = {"ok": True, "results": [{"text": TECH.text}]}
    assert McpSearch(False, "", hits).healthy_for("eng.user")
    with pytest.raises(AssertionError, match="structured results"):
        McpSearch(True, "unavailable: permissions", hits).assert_unavailable()


def test_outage_checks_decoded_json() -> None:
    """Detect a token returned with a Unicode escape in the error body."""
    response = httpx.Response(
        503, text=r'{"error":{"code":"dependency_unavailable","message":"CANARY\u002dTECH"}}'
    )
    with pytest.raises(AssertionError, match="exposed"):
        assert_outage_response(response, where="search")


@pytest.mark.parametrize("answer", ["CANARY-TECH", NOTE.text])
def test_project_narrowing_applies_to_answer_with_valid_citations(answer: str) -> None:
    """Reject readable technical text outside the requested internal project."""
    body = {"answer": answer, "citations": [{"snippet": ARCH.text}]}
    with pytest.raises(AssertionError, match="out-of-scope"):
        assert_sources(("create_chat_completion", "in_scope"), Column.ENG, body)
    assert_sources(("create_chat_completion", "whole"), Column.ENG, body)


def test_logged_exception_includes_ordinary_note_and_secret() -> None:
    """Inspect exception text and report only the safe note and credential names."""
    try:
        raise ValueError(f"{NOTE.text} synthetic-secret")
    except ValueError:
        record = logging.makeLogRecord({"msg": "read failed", "exc_info": sys.exc_info()})
    found = telemetry_leaks(record_texts(record), {"test key": "synthetic-secret"})
    assert found == {f"{NOTE.source_key}/{NOTE.name}", "test key"}
    assert record.exc_text is None


def test_span_status_includes_ordinary_note() -> None:
    """Catch document text recorded solely in the span status description."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        with provider.get_tracer("test").start_as_current_span("search") as span:
            span.set_status(Status(StatusCode.ERROR, NOTE.text))
        (finished,) = exporter.get_finished_spans()
        assert telemetry_leaks(span_texts(finished), {}) == {f"{NOTE.source_key}/{NOTE.name}"}
    finally:
        provider.shutdown()


def test_stack_outage_is_explicit() -> None:
    """A plain stack run never defaults to stopping a checkout's database."""
    assert postgres_container({}) is None
    stores = StackStores("http://test", Mock(), Mock(), container=None)
    with pytest.raises(pytest.skip.Exception, match="outage disabled"):
        stores.postgres_stopped()
    commands = {
        POSTGRES_STOP_VARIABLE: "docker stop review-pg",
        POSTGRES_START_VARIABLE: "docker start review-pg",
    }
    assert postgres_container(commands) == "review-pg"


@pytest.mark.parametrize(
    ("stop", "start"),
    [
        (None, "docker start pg"),
        ("docker stop pg", None),
        ("docker stop pg", "docker start other"),
        ("docker stop pg other", "docker start pg other"),
        ("docker stop --all", "docker start --all"),
        ("unexpected stop pg", "unexpected start pg"),
    ],
)
def test_unsafe_postgres_commands_are_refused(stop: str | None, start: str | None) -> None:
    """Reject partial, mismatched and unverified commands before any Docker call."""
    commands = {POSTGRES_STOP_VARIABLE: stop, POSTGRES_START_VARIABLE: start}
    with pytest.raises(ValueError, match="same disposable container"):
        postgres_container({name: value for name, value in commands.items() if value is not None})


def test_outage_pins_restartable_container_to_the_database() -> None:
    """Use the immutable ID for both operations and reject a different server or port."""
    inspection = f"{CONTAINER_ID} true persistent {PORTS}"
    database = make_url("postgresql+asyncpg://127.0.0.1:5433/acl")
    assert checked_container_id(database, inspection) == CONTAINER_ID
    for other in (
        database.set(host="db.example.com"),
        database.set(port=5432),
        database.update_query_dict({"host": "db.example.com"}),
    ):
        with pytest.raises(ValueError):
            checked_container_id(other, inspection)
    for state in ("true ephemeral", "true persistent-tmpfs", "false persistent"):
        with pytest.raises(ValueError, match="running PostgreSQL"):
            checked_container_id(database, f"{CONTAINER_ID} {state} {PORTS}")


def test_outage_accepts_a_port_published_on_every_interface() -> None:
    """Accept the empty HostIp that ``docker run -p 5433:5432`` records, on its port only."""
    everywhere = json.dumps([{"HostIp": "", "HostPort": "5433"}])
    inspection = f"{CONTAINER_ID} true persistent {everywhere}"
    database = make_url("postgresql+asyncpg://127.0.0.1:5433/acl")
    assert checked_container_id(database, inspection) == CONTAINER_ID
    with pytest.raises(ValueError, match="fixed port"):
        checked_container_id(database.set(port=5432), inspection)


@pytest.fixture
def failing_restart(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Answer Docker as a restartable container whose ``docker start`` fails; return its owner."""

    async def docker(*args: str) -> str:
        """Fail ``docker start``; describe the container to ``inspect``; accept the rest."""
        if args[0] == "start":
            raise RuntimeError("Docker start failed with status 1")
        return f"{CONTAINER_ID} true persistent {PORTS}" if args[0] == "inspect" else ""

    monkeypatch.setattr(e2e_postgres, "_docker", docker)
    return Mock(url=make_url("postgresql+asyncpg://127.0.0.1:5433/acl"))


@pytest.mark.asyncio
async def test_outage_failed_restart_keeps_the_tests_own_failure(failing_restart: Mock) -> None:
    """A failing test's error stays on top when the restart after it fails too.

    Mutant killed: a restart in ``finally`` whose Docker error replaces the leak the test
    found.
    """
    with pytest.raises(AssertionError, match="leaked CANARY-EMPLOYEES") as failure:
        async with stack_postgres_stopped("http://test", failing_restart, "review-pg"):
            raise AssertionError("leaked CANARY-EMPLOYEES")

    assert failure.value.__notes__ == [
        "Restarting PostgreSQL after the failure also failed at docker start (RuntimeError). "
        "PostgreSQL may still be down: start the container and check /readyz before the next run."
    ]


class _DriverError(Exception):
    """A driver error carrying the SQLSTATE PostgreSQL answered with."""

    def __init__(self, sqlstate: str) -> None:
        """Carry ``sqlstate`` as asyncpg's errors do."""
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _wrapped(sqlstate: str, *, in_cause: bool = False) -> DBAPIError:
    """Return a ``DBAPIError`` over a driver error, or over an adapter error it caused."""
    orig: Exception = _DriverError(sqlstate)
    if in_cause:
        adapted = Exception("adapted")
        adapted.__cause__ = orig
        orig = adapted
    return DBAPIError("SELECT 1", None, orig)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_outage_refused_login_stops_the_readiness_wait_and_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused login ends the wait for SQL at once, and the note names that step.

    Mutant killed: a wrapped refused password retried until the five-minute wait runs out.
    """

    async def docker(*args: str) -> str:
        """Describe the container to ``inspect``; accept every other Docker command."""
        return f"{CONTAINER_ID} true persistent {PORTS}" if args[0] == "inspect" else ""

    monkeypatch.setattr(e2e_postgres, "_docker", docker)
    owner = Mock(url=make_url("postgresql+asyncpg://127.0.0.1:5433/acl"))
    owner.connect.side_effect = _wrapped("28P01")

    with pytest.raises(AssertionError, match="leaked CANARY-EMPLOYEES") as failure:
        async with stack_postgres_stopped("http://test", owner, "review-pg"):
            raise AssertionError("leaked CANARY-EMPLOYEES")

    assert failure.value.__notes__ == [
        "Restarting PostgreSQL after the failure also failed at the wait for SQL and /readyz "
        "(DBAPIError). PostgreSQL may still be down: start the container and check /readyz "
        "before the next run."
    ]


@pytest.mark.parametrize(
    ("error", "retried"),
    [
        (asyncpg.CannotConnectNowError("starting up"), True),
        (asyncpg.ConnectionDoesNotExistError("lost"), True),
        (ConnectionResetError(), True),
        (httpx.ConnectError("refused"), True),
        (_wrapped("57P01"), True),
        (_wrapped("28P01"), False),
        (_wrapped("3D000"), False),
        (_wrapped("28000", in_cause=True), False),
        (asyncpg.InvalidPasswordError("refused"), False),
        (ValueError("unexpected"), False),
    ],
    ids=[
        "starting-up",
        "lost-connection",
        "reset-socket",
        "api-unreachable",
        "wrapped-shutdown",
        "wrapped-refused-password",
        "wrapped-unknown-database",
        "wrapped-refused-login-in-cause",
        "refused-password",
        "unexpected",
    ],
)
def test_restart_retries_only_what_a_restarting_server_raises(
    error: BaseException, *, retried: bool
) -> None:
    """A restart's passing errors are retried; a refused login or unknown database is not.

    Mutant killed: every ``DBAPIError`` retried, so a wrong password or database name
    waits five minutes instead of failing at once.
    """
    assert restart_retries(error) is retried


@pytest.mark.asyncio
async def test_outage_failed_restart_after_a_passing_test_fails(failing_restart: Mock) -> None:
    """A restart that fails after a passing test fails the test, so the outage is not missed."""
    with pytest.raises(RuntimeError, match="start failed"):
        async with stack_postgres_stopped("http://test", failing_restart, "review-pg"):
            pass


def test_project_environment_reads_env_files_then_puts_os_environ_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stack run reads its env-file values in the block, and no later test sees them.

    Mutant killed: env files loaded for the whole session, so tests of every package run
    with the development stack's variables.
    """
    monkeypatch.delenv(MCP_URL_VARIABLE, raising=False)

    def load(root: Path) -> tuple[Path, ...]:
        """Set the MCP URL as an env file would, and report no file loaded."""
        os.environ[MCP_URL_VARIABLE] = "http://127.0.0.1:1/mcp"
        return ()

    monkeypatch.setattr(e2e_stack, "load_project_environment", load)

    with project_environment() as environ:
        assert environ[MCP_URL_VARIABLE] == "http://127.0.0.1:1/mcp"

    assert MCP_URL_VARIABLE not in os.environ


def test_in_process_environment_with_shell_otlp_endpoint_disables_export(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The in-process app never exports telemetry to the collector a developer's shell names."""
    monkeypatch.setenv(ENDPOINT_ENV_VAR, "http://127.0.0.1:1")
    monkeypatch.setenv(OTEL_EXPORTER_OTLP_HEADERS, "authorization=synthetic-token")
    monkeypatch.delenv(SDK_DISABLED_ENV_VAR, raising=False)
    assert export_enabled()
    environment = in_process._environment(
        tmp_path,
        owner_url="postgresql+asyncpg://owner@127.0.0.1:1/acl",
        qdrant_url="http://127.0.0.1:1",
        closed=1,
    )
    in_process.apply_environment(monkeypatch, environment)
    assert not export_enabled()
    assert OTEL_EXPORTER_OTLP_HEADERS not in os.environ
