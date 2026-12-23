"""Terminal SSE delivery and task identity across streamed frames."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

import pytest

from harborrag_app.api.sse import bounded_sse_frames
from harborrag_app.operations.sse import sse_frame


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
