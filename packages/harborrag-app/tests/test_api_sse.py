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
    """A key check that holds 10 ms for ``passes`` calls, then raises ``failure`` on each."""

    def __init__(self, failure: Exception, *, passes: int = 0) -> None:
        self.failure = failure
        self.passes = passes
        self.calls = 0

    async def __call__(self) -> float:
        self.calls += 1
        if self.calls > self.passes:
            raise self.failure
        return 0.01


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
    recheck = StreamRecheck(check, due_at=loop.time() + 0.01)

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
async def test_a_passing_key_check_keeps_relaying_and_runs_each_time_it_lapses() -> None:
    """Every frame is relayed while the key check passes, and each lapsed check runs again.

    Kills the mutant: the check run once, so a later revocation is never seen.
    """

    async def slow_source() -> AsyncGenerator[bytes, None]:
        for index in range(3):
            await asyncio.sleep(0.03)
            yield sse_frame("progress", {"index": index})

    check = _KeyCheck(HarborAuthError("missing or invalid credentials"), passes=100)
    loop = asyncio.get_running_loop()
    recheck = StreamRecheck(check, due_at=loop.time() + 0.01)

    frames = await _collect(rechecked_frames(slow_source(), recheck=recheck))

    assert frames == [sse_frame("progress", {"index": index}) for index in range(3)]
    assert check.calls >= 3


@pytest.mark.asyncio
async def test_a_slow_key_check_holds_from_when_it_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that takes 30 s and holds 5 s is not due again until 5 s after its answer.

    Kills the mutant that reads the clock before the check: the result has lapsed on
    arrival, so every frame waits for another check.
    """
    loop = asyncio.get_running_loop()
    clock = [loop.time()]
    monkeypatch.setattr(loop, "time", lambda: clock[0])
    checks: list[float] = []

    async def slow_check() -> float:
        clock[0] += 30
        checks.append(clock[0])
        return 5

    async def source() -> AsyncGenerator[bytes, None]:
        for index in range(3):
            yield sse_frame("progress", {"index": index})

    recheck = StreamRecheck(slow_check, due_at=clock[0])

    frames = [frame async for frame in rechecked_frames(source(), recheck=recheck)]

    assert len(frames) == 3
    assert len(checks) == 1


@pytest.mark.asyncio
async def test_a_check_due_before_the_first_frame_runs_before_it_is_sent() -> None:
    """A request whose key check stopped holding is checked again before any frame.

    Kills the mutant: the first check timed from the stream's start, so an answer that took
    longer than its check holds is sent on a key check that is out of date.
    """
    closed: list[bool] = []
    check = _KeyCheck(HarborAuthError("missing or invalid credentials"))
    loop = asyncio.get_running_loop()
    recheck = StreamRecheck(check, due_at=loop.time() - 1)

    frames = await _collect(rechecked_frames(_quiet_after_one_frame(closed), recheck=recheck))

    assert [frame.split(b"\n", 1)[0] for frame in frames] == [b"event: error"]
    assert closed == [True]
