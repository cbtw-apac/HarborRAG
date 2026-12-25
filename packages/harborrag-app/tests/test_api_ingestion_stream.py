"""Contract tests for the ingestion task SSE stream (ML2): replay + live tail."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi import Response
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.dependencies import ResponseContext
from harborrag_app.api.settings import ApiSettings
from harborrag_app.api.sse import StreamRecheck
from harborrag_app.api.v1.ingestion.routes import stream_ingestion
from harborrag_app.operations import LocalOperations, Scope
from harborrag_app.operations.principal import Principal
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.contracts.events import HarborEvent

pytestmark = pytest.mark.unit


class _StreamingAppService(MockAppService):
    """MockAppService plus a test-controllable stream_ingestion_events()."""

    def __init__(self, *, events: list[HarborEvent]) -> None:
        super().__init__()
        self._events = events
        self.last_after_seq: int | None = None

    async def stream_ingestion_events(
        self, task_id: str, *, after_seq: int | None = None
    ) -> AsyncIterator[HarborEvent]:
        del task_id
        self.last_after_seq = after_seq
        for event in self._events:
            yield event


def _sse_frames(body: str) -> list[tuple[str, dict[str, object]]]:
    return [(name, data) for name, data, _id in _sse_frames_with_id(body)]


def _sse_frames_with_id(body: str) -> list[tuple[str, dict[str, object], str | None]]:
    if not body.strip():
        return []
    frames = []
    for block in body.strip().split("\n\n"):
        lines = block.splitlines()
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
        data = next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
        event_id = next(
            (line.removeprefix("id: ") for line in lines if line.startswith("id: ")), None
        )
        frames.append((event, json.loads(data), event_id))
    return frames


async def _key_still_valid() -> float:
    """A key check that always passes for ten minutes, for streams whose key stays valid."""
    return 600.0


_PASSING_RECHECK = StreamRecheck(_key_still_valid, due_at=0.0)
"""The re-check a directly called route gets: it runs once at once, then every ten minutes."""


def _context(deadline_seconds: float = 600.0) -> ResponseContext:
    settings = ApiSettings.model_construct(api_stream_timeout_seconds=deadline_seconds)
    return ResponseContext(settings, Response())


def _client(
    service: MockAppService, monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> TestClient:
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    return TestClient(create_fastapi_app(ApiSettings()), headers=access.headers("DEFAULT.admin"))


def test_stream_replays_backlog_and_closes_for_an_already_terminal_task(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """A terminal task's stream is pure backlog replay -- no live tail is opened."""
    events = [
        HarborEvent(name="task.t1.run.status", trace_id="t1", payload={"n": 1}),
        HarborEvent(name="task.t1.run.completed", trace_id="t1", payload={"n": 2}),
    ]
    service = _StreamingAppService(events=events)
    with _client(service, monkeypatch, access) as client:
        response = client.get("/v1/admin/ingestions/t1/events")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(response.text)
    assert [name for name, _ in frames] == ["run.status", "run.completed"]
    assert frames[0][1] == {"n": 1}


def test_stream_frames_carry_the_event_sequence_as_the_sse_id(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """Each frame's ``id:`` is the durable seq, so a client can resume past it."""
    events = [
        HarborEvent(name="task.t1.run.status", trace_id="t1", payload={"n": 1}, seq=5),
        HarborEvent(name="task.t1.run.completed", trace_id="t1", payload={"n": 2}, seq=6),
    ]
    service = _StreamingAppService(events=events)
    with _client(service, monkeypatch, access) as client:
        response = client.get("/v1/admin/ingestions/t1/events")

    frames = _sse_frames_with_id(response.text)
    assert [event_id for _, _, event_id in frames] == ["5", "6"]


@pytest.mark.parametrize("sequence", [5, 2**31 - 1], ids=["small", "largest-stored"])
def test_stream_forwards_last_event_id_header_as_the_backlog_cursor(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
    sequence: int,
) -> None:
    """A reconnecting EventSource's Last-Event-ID resumes the backlog past it."""
    service = _StreamingAppService(events=[])
    with _client(service, monkeypatch, access) as client:
        response = client.get(
            "/v1/admin/ingestions/t1/events", headers={"Last-Event-ID": str(sequence)}
        )

    assert response.status_code == 200
    assert service.last_after_seq == sequence


@pytest.mark.parametrize(
    "last_event_id",
    ["not-a-number", "-1", str(2**31), "9" * 20],
    ids=["text", "negative", "past-the-column", "past-64-bits"],
)
def test_stream_ignores_a_malformed_last_event_id_header(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
    last_event_id: str,
) -> None:
    """A Last-Event-ID no stored event has is ignored, and the stream starts from the beginning.

    Mutant killed: a number the event store cannot compare passed on, which PostgreSQL's
    driver refuses, so a malformed header reads as a server failure.
    """
    service = _StreamingAppService(events=[])
    with _client(service, monkeypatch, access) as client:
        response = client.get(
            "/v1/admin/ingestions/t1/events", headers={"Last-Event-ID": last_event_id}
        )

    assert response.status_code == 200
    assert service.last_after_seq is None


def test_stream_of_a_task_with_no_backlog_returns_an_empty_stream(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """A run with no events yet answers 200 with an empty event stream."""
    service = _StreamingAppService(events=[])
    with _client(service, monkeypatch, access) as client:
        response = client.get("/v1/admin/ingestions/t1/events")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert _sse_frames(response.text) == []


def test_stream_of_another_tenants_run_is_a_plain_enveloped_404(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """Another tenant's run answers a JSON 404 not_found, not a stream."""
    with _client(MockAppService(), monkeypatch, access) as client:
        response = client.get(
            "/v1/admin/ingestions/t1/events", headers=access.headers("globex.admin")
        )

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_stream_closes_the_app_service_generator_on_early_disconnect() -> None:
    """Closing the SSE body iterator early must close the app-service stream too.

    Starlette closes/cancels the response body iterator when a client
    disconnects mid-tail. Without ``_frames``'s ``finally: await
    events.aclose()``, that cancellation would abandon whatever the app
    service still held open (e.g. an event-bus subscription -- see
    AppService.stream_ingestion_events) to be cleaned up only whenever
    Python's GC gets around to it, instead of deterministically.
    """
    closed = {"value": False}
    progress_event = HarborEvent(name="task.t1.run.status", trace_id="t1", payload={"n": 1}, seq=1)

    class _HangingAppService(MockAppService):
        async def stream_ingestion_events(
            self, task_id: str, *, after_seq: int | None = None
        ) -> AsyncIterator[HarborEvent]:
            del task_id, after_seq
            try:
                yield progress_event
                await asyncio.Event().wait()
            finally:
                closed["value"] = True

    response = await stream_ingestion(
        "t1",
        operations=LocalOperations(_HangingAppService()),
        scope=Scope(
            Principal(subject="test", role="editor", tenant_ids=frozenset({"DEFAULT"})), "DEFAULT"
        ),
        context=_context(),
        recheck=_PASSING_RECHECK,
        last_event_id=None,
    )
    body = response.body_iterator
    first_chunk = await body.__anext__()
    assert first_chunk.startswith(b"id: 1\nevent: run.status\n")
    assert closed["value"] is False

    await body.aclose()

    assert closed["value"] is True


@pytest.mark.asyncio
async def test_stream_sends_a_ping_comment_while_the_run_is_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While a run is quiet the stream sends ping comments between its events."""
    monkeypatch.setattr("harborrag_app.api.v1.ingestion.routes.HEARTBEAT_SECONDS", 0.01)

    class _QuietAppService(MockAppService):
        async def stream_ingestion_events(
            self, task_id: str, *, after_seq: int | None = None
        ) -> AsyncIterator[HarborEvent]:
            del task_id, after_seq
            yield HarborEvent(name="task.t1.run.status", trace_id="t1", seq=1)
            await asyncio.sleep(0.05)
            yield HarborEvent(name="task.t1.run.completed", trace_id="t1", seq=2)

    response = await stream_ingestion(
        "t1",
        operations=LocalOperations(_QuietAppService()),
        scope=Scope(
            Principal(subject="test", role="editor", tenant_ids=frozenset({"DEFAULT"})), "DEFAULT"
        ),
        context=_context(),
        recheck=_PASSING_RECHECK,
        last_event_id=None,
    )
    chunks = [chunk async for chunk in response.body_iterator]

    assert b": ping\n\n" in chunks
    assert chunks[-1].startswith(b"id: 2\nevent: run.completed\n")


@pytest.mark.asyncio
async def test_disconnect_while_idle_between_pings_closes_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that disconnects while the stream is idle closes the event source cleanly."""
    monkeypatch.setattr("harborrag_app.api.v1.ingestion.routes.HEARTBEAT_SECONDS", 0.01)
    closed = {"value": False}

    class _IdleAppService(MockAppService):
        async def stream_ingestion_events(
            self, task_id: str, *, after_seq: int | None = None
        ) -> AsyncIterator[HarborEvent]:
            del task_id, after_seq
            try:
                yield HarborEvent(name="task.t1.run.status", trace_id="t1", seq=1)
                await asyncio.Event().wait()
            finally:
                closed["value"] = True

    response = await stream_ingestion(
        "t1",
        operations=LocalOperations(_IdleAppService()),
        scope=Scope(
            Principal(subject="test", role="editor", tenant_ids=frozenset({"DEFAULT"})), "DEFAULT"
        ),
        context=_context(),
        recheck=_PASSING_RECHECK,
        last_event_id=None,
    )
    body = response.body_iterator
    await body.__anext__()
    assert await body.__anext__() == b": ping\n\n"
    consumer = asyncio.ensure_future(body.__anext__())
    await asyncio.sleep(0.005)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    await body.aclose()

    assert closed["value"] is True


@pytest.mark.asyncio
async def test_stream_past_its_deadline_ends_with_a_deadline_exceeded_error_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that outlives its deadline ends with a deadline-exceeded error event."""
    monkeypatch.setattr("harborrag_app.api.v1.ingestion.routes.HEARTBEAT_SECONDS", 1.0)

    class _EndlessAppService(MockAppService):
        async def stream_ingestion_events(
            self, task_id: str, *, after_seq: int | None = None
        ) -> AsyncIterator[HarborEvent]:
            del task_id, after_seq
            yield HarborEvent(name="task.t1.run.status", trace_id="t1", seq=1)
            await asyncio.Event().wait()

    response = await stream_ingestion(
        "t1",
        operations=LocalOperations(_EndlessAppService()),
        scope=Scope(
            Principal(subject="test", role="editor", tenant_ids=frozenset({"DEFAULT"})), "DEFAULT"
        ),
        context=_context(0.05),
        recheck=_PASSING_RECHECK,
        last_event_id=None,
    )
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0].startswith(b"id: 1\nevent: run.status\n")
    assert chunks[-1].startswith(b"event: error\n")
    assert json.loads(chunks[-1].split(b"data: ")[1])["code"] == "deadline_exceeded"


class _FailingAppService(MockAppService):
    """A run whose events can no longer be read after the first one."""

    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self._failure = failure

    async def stream_ingestion_events(
        self, task_id: str, *, after_seq: int | None = None
    ) -> AsyncIterator[HarborEvent]:
        del task_id, after_seq
        yield HarborEvent(name="task.t1.run.status", trace_id="t1", payload={"n": 1}, seq=1)
        raise self._failure


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (
            HarborUnavailableError("postgres is unavailable"),
            {"code": "dependency_unavailable", "message": "postgres is unavailable"},
        ),
        (TimeoutError(), {"code": "internal_error", "message": "Internal server error"}),
    ],
    ids=["store_down", "timeout_of_the_source"],
)
def test_a_run_whose_events_can_no_longer_be_read_ends_with_one_error_event(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
    failure: Exception,
    error: dict[str, object],
) -> None:
    """A source that fails while a run is tailed ends the stream with the reason.

    Mutant killed: a timeout of the source taken for the stream's own deadline, which tells
    a watcher that the stream was open too long.
    """
    with _client(_FailingAppService(failure), monkeypatch, access) as client:
        response = client.get("/v1/admin/ingestions/t1/events")

    assert response.status_code == 200
    assert _sse_frames(response.text) == [("run.status", {"n": 1}), ("error", error)]


def test_route_streams_the_whole_run_sequence_with_increasing_ids(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """The route streams the whole run's events in order, each with an increasing event ID."""
    sequence = [
        (
            "run.status",
            {
                "status": "running",
                "counters": {"discovered": 2, "processed": 0, "skipped": 0, "failed": 0},
            },
        ),
        ("stage.progress", {"stage": "publish", "done": 1, "total": 2}),
        (
            "document.failed",
            {"document_id": "d1", "stage": "interpret", "error_category": "parse_failed"},
        ),
        (
            "run.status",
            {
                "status": "paused",
                "counters": {"discovered": 2, "processed": 1, "skipped": 0, "failed": 1},
            },
        ),
        (
            "run.completed",
            {
                "counters": {"discovered": 2, "processed": 1, "skipped": 0, "failed": 1},
                "finish_reason": "failed",
            },
        ),
    ]
    events = [
        HarborEvent(name=f"task.t1.{name}", trace_id="t1", payload=payload, seq=index * 10)
        for index, (name, payload) in enumerate(sequence, start=1)
    ]
    with _client(_StreamingAppService(events=events), monkeypatch, access) as client:
        response = client.get("/v1/admin/ingestions/t1/events")

    frames = _sse_frames_with_id(response.text)
    assert [name for name, _, _ in frames] == [name for name, _ in sequence]
    assert [payload for _, payload, _ in frames] == [payload for _, payload in sequence]
    ids = [int(event_id) for _, _, event_id in frames]
    assert ids == sorted(set(ids))


class _Operations:
    def __init__(self, status: str) -> None:
        self._status = status

    async def get(self, *, tenant_id: str, ingestion_id: str) -> dict[str, object]:
        return {"ingestion_id": ingestion_id, "tenant_id": tenant_id, "status": self._status}


class _QuietAppService(MockAppService):
    """A run with nothing to send: the stream stays open until the caller leaves."""

    def __init__(self, status: str = "paused") -> None:
        super().__init__()
        self.ingestion_operations = _Operations(status)

    async def stream_ingestion_events(
        self, task_id: str, *, after_seq: int | None = None
    ) -> AsyncIterator[HarborEvent]:
        del task_id, after_seq
        await asyncio.Event().wait()
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_a_quiet_run_opens_at_once_and_ends_with_a_deadline_error_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quiet run opens with a ping and ends with an error event at the deadline."""
    monkeypatch.setattr("harborrag_app.api.v1.ingestion.routes.HEARTBEAT_SECONDS", 0.01)
    response = await stream_ingestion(
        "t1",
        operations=LocalOperations(_QuietAppService()),
        scope=Scope(
            Principal(subject="test", role="editor", tenant_ids=frozenset({"DEFAULT"})), "DEFAULT"
        ),
        context=_context(0.1),
        recheck=_PASSING_RECHECK,
        last_event_id="7",
    )
    chunks = [chunk async for chunk in response.body_iterator]

    assert b": ping\n\n" in chunks
    assert chunks[-1].startswith(b"event: error\n")
    assert json.loads(chunks[-1].split(b"data: ")[1])["code"] == "deadline_exceeded"


@pytest.mark.asyncio
async def test_a_quiet_run_pings_and_outlives_the_request_timeout(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """The stream deadline is longer than the request deadline: the stream must not be cut.

    The window is timed from the moment the stream opens, not from the request: a fresh
    app sets up its routes on its first request, and on a loaded CI runner that one-off
    work took most of the heartbeat budget. The stream still has to outlive the request
    deadline, which the window covers with room to spare.
    """
    monkeypatch.setattr("harborrag_app.api.v1.ingestion.routes.HEARTBEAT_SECONDS", 0.2)
    monkeypatch.setattr(api_app, "select_app_service", lambda: (_QuietAppService(), "test"))
    settings = ApiSettings(api_request_timeout_seconds=1.0, api_stream_timeout_seconds=5.0)
    app = create_fastapi_app(settings)
    sent: list[dict[str, object]] = []
    closed = asyncio.Event()
    stream_opened = asyncio.Event()

    requested = False

    async def receive() -> dict[str, object]:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await closed.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)
        if message["type"] == "http.response.start":
            stream_opened.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/v1/admin/ingestions/t1/events",
        "raw_path": b"/v1/admin/ingestions/t1/events",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"last-event-id", b"7"),
            (b"host", b"test"),
            (b"authorization", access.headers("DEFAULT.admin")["Authorization"].encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "state": {},
    }
    async with app.router.lifespan_context(app):
        call = asyncio.ensure_future(app(scope, receive, send))
        await asyncio.wait_for(stream_opened.wait(), timeout=10)
        await asyncio.sleep(1.6)
        still_open = not call.done()
        call.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await call

    assert still_open
    start = next(m for m in sent if m["type"] == "http.response.start")
    pings = [m for m in sent if m.get("body") == b": ping\n\n"]
    assert start["status"] == 200
    assert len(pings) >= 5


def test_reconnecting_to_an_ended_run_with_nothing_after_the_id_answers_204(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """Reconnecting to an ended run with no later events answers 204 with no body."""
    service = _StreamingAppService(events=[])
    service.ingestion_operations = _Operations("succeeded")
    with _client(service, monkeypatch, access) as client:
        response = client.get("/v1/admin/ingestions/t1/events", headers={"Last-Event-ID": "9"})

    assert response.status_code == 204
    assert response.content == b""


def test_an_ended_run_with_events_after_the_id_still_streams(
    monkeypatch: pytest.MonkeyPatch,
    access: AccessFixture,
) -> None:
    """An ended run that still has events after the Last-Event-ID streams them."""
    events = [HarborEvent(name="task.t1.run.completed", trace_id="t1", payload={}, seq=9)]
    service = _StreamingAppService(events=events)
    service.ingestion_operations = _Operations("succeeded")
    with _client(service, monkeypatch, access) as client:
        response = client.get("/v1/admin/ingestions/t1/events", headers={"Last-Event-ID": "8"})

    assert response.status_code == 200
    assert [name for name, _ in _sse_frames(response.text)] == ["run.completed"]
