"""Terminal SSE delivery and task identity across streamed frames."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator

import pytest

from harborrag_app.api.sse import StreamRecheck, bounded_sse_frames, rechecked_frames
from harborrag_app.operations.sse import sse_frame
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["response.completed", "response.error", "result"])
async def test_terminal_frame_does_not_gain_a_timeout_error_during_slow_delivery(
    terminal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sending the yielded bytes can take longer than the remaining deadline."""
    closed = False

    async def source() -> AsyncGenerator[bytes, None]:
        nonlocal closed
        try:
            yield sse_frame(terminal, {"id": "answer-1"})
            pytest.fail("a terminal frame must close its source without requesting another frame")
        finally:
            closed = True

    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    stream = bounded_sse_frames(
        source(),
        timeout_seconds=1,
        error_message="deadline exceeded",
        terminal_events=(terminal,),
    )
    assert await anext(stream) == sse_frame(terminal, {"id": "answer-1"})
    now += 2
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert closed


@pytest.mark.asyncio
async def test_a_numbered_terminal_frame_does_not_gain_a_timeout_error_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``id:``-prefixed frames (chat) name their event after that line, not at byte 0."""
    closed = False

    async def source() -> AsyncGenerator[bytes, None]:
        nonlocal closed
        try:
            yield sse_frame("run.completed", {"id": "answer-1"}, event_id=7)
            pytest.fail("a terminal frame must close its source without requesting another frame")
        finally:
            closed = True

    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    stream = bounded_sse_frames(
        source(),
        timeout_seconds=1,
        error_message="deadline exceeded",
        terminal_events=("run.completed",),
    )
    assert await anext(stream) == sse_frame("run.completed", {"id": "answer-1"}, event_id=7)
    now += 2
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_id", "number_timeout_event", "timeout_id"),
    [(42, False, None), (1, True, 2)],
    ids=["durable-replay-cursor", "chat-delivery-order"],
)
async def test_timeout_id_respects_the_streams_numbering_policy(
    first_id: int,
    number_timeout_event: bool,
    timeout_id: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Advance a chat sequence without inventing a stored event on reconnect."""
    first = sse_frame("progress", {}, event_id=first_id)

    async def source() -> AsyncGenerator[bytes, None]:
        yield first
        pytest.fail("the deadline expired during delivery")

    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    stream = bounded_sse_frames(
        source(),
        timeout_seconds=1,
        error_message="deadline exceeded",
        number_timeout_event=number_timeout_event,
    )
    assert await anext(stream) == first
    now += 2
    assert [frame async for frame in stream] == [
        sse_frame(
            "error",
            {"code": "deadline_exceeded", "message": "deadline exceeded"},
            event_id=timeout_id,
        )
    ]


@pytest.mark.asyncio
async def test_frame_production_keeps_the_consumers_task_identity() -> None:
    """A lease heartbeat must cancel this same live task on every provider read."""
    owner = asyncio.current_task()
    observed: list[asyncio.Task[object] | None] = []

    async def source() -> AsyncGenerator[bytes, None]:
        for index in range(3):
            observed.append(asyncio.current_task())
            await asyncio.sleep(0)
            yield sse_frame("progress", {"index": index})

    stream = bounded_sse_frames(source(), timeout_seconds=1, error_message="deadline exceeded")
    assert len([frame async for frame in stream]) == 3
    assert observed == [owner, owner, owner]


class _KeyCheck:
    """A key check that passes ``passes`` times, then raises ``failure`` on every call."""

    def __init__(self, failure: Exception, *, passes: int = 0) -> None:
        self.failure = failure
        self.passes = passes
        self.calls = 0

    async def __call__(self) -> None:
        self.calls += 1
        if self.calls > self.passes:
            raise self.failure


async def _quiet_after_one_frame(closed: list[bool]) -> AsyncGenerator[bytes, None]:
    try:
        yield sse_frame("run.status", {"n": 1})
        await asyncio.Event().wait()
    finally:
        closed.append(True)


async def _collect(stream: AsyncIterator[bytes]) -> list[bytes]:
    async with asyncio.timeout(2):
        return [frame async for frame in stream]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (HarborAuthError("missing or invalid credentials"), "unauthenticated"),
        (HarborNotFoundError("not found"), "not_found"),
        (
            HarborAuthorizationUnavailableError("permission store unavailable"),
            "dependency_unavailable",
        ),
    ],
    ids=["revoked_key", "revoked_grant", "store_down"],
)
async def test_a_quiet_stream_ends_with_one_error_frame_when_its_key_check_fails(
    failure: Exception, code: str
) -> None:
    """A stream that sends nothing is still re-checked, and a failed check ends it once.

    Kills the mutants: the check run only when a frame arrives, which leaves a quiet stream
    open; and a failed check that leaves the stream open or sends no error frame.
    """
    closed: list[bool] = []
    check = _KeyCheck(failure)
    loop = asyncio.get_running_loop()
    recheck = StreamRecheck(check, interval_seconds=0.01, checked_at=loop.time())

    frames = await _collect(rechecked_frames(_quiet_after_one_frame(closed), recheck=recheck))

    assert frames[0] == sse_frame("run.status", {"n": 1})
    assert len(frames) == 2
    assert frames[1].startswith(b"event: error\n")
    assert json.loads(frames[1].split(b"data: ")[1]) == {
        "code": code,
        "message": str(failure),
    }
    assert check.calls == 1
    assert closed == [True]


@pytest.mark.asyncio
async def test_a_passing_key_check_keeps_relaying_and_runs_every_interval() -> None:
    """Every frame is relayed while the key check passes, and the check runs on each interval.

    Kills the mutant: the check run once, so a later revocation is never seen.
    """

    async def slow_source() -> AsyncGenerator[bytes, None]:
        for index in range(3):
            await asyncio.sleep(0.03)
            yield sse_frame("progress", {"index": index})

    check = _KeyCheck(HarborAuthError("missing or invalid credentials"), passes=100)
    loop = asyncio.get_running_loop()
    recheck = StreamRecheck(check, interval_seconds=0.01, checked_at=loop.time())

    frames = await _collect(rechecked_frames(slow_source(), recheck=recheck))

    assert frames == [sse_frame("progress", {"index": index}) for index in range(3)]
    assert check.calls >= 3


@pytest.mark.asyncio
async def test_a_check_due_before_the_first_frame_runs_before_it_is_sent() -> None:
    """A request whose key check is older than the interval is checked before any frame.

    Kills the mutant: the first check timed from the stream's start, so an answer that took
    longer than the interval is sent on a key check that is out of date.
    """
    closed: list[bool] = []
    check = _KeyCheck(HarborAuthError("missing or invalid credentials"))
    loop = asyncio.get_running_loop()
    recheck = StreamRecheck(check, interval_seconds=60, checked_at=loop.time() - 61)

    frames = await _collect(rechecked_frames(_quiet_after_one_frame(closed), recheck=recheck))

    assert [frame.split(b"\n", 1)[0] for frame in frames] == [b"event: error"]
    assert closed == [True]
