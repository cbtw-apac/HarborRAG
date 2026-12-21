"""Regression cases for the HTTP matrix's leak checks and stack outage safeguards."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import timedelta
from unittest.mock import Mock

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
)
from e2e_stack import StackStores
from e2e_target import Column, E2eMode, E2eTarget, wait_for
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import make_url

from harborrag_core.security.canary_corpus import CANARY_CORPUS, canary_documents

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
