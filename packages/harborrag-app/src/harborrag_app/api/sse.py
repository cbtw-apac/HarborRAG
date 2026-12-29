"""HTTP stream deadline, heartbeat and key re-check for Server-Sent Events responses.

Owns the server-side wall-clock budget, keep-alive pings and the periodic key check of a
streamed response. The event framing itself lives in ``harborrag_app.operations.sse``. A
stream that cannot go on ends with exactly one in-band ``error`` frame, never a truncated
body.

Typical usage example:

    body = rechecked_frames(completion.events, recheck=recheck)
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from harborrag_app.operations.errors import error_body
from harborrag_app.operations.sse import sse_frame
from harborrag_core.contracts.errors import HarborError
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_engine.security.decision import note_refusal

logger = logging.getLogger("harborrag.app.api.sse")

STREAM_DEADLINE_ERROR_CODE = "deadline_exceeded"


@dataclass(frozen=True, slots=True)
class StreamRecheck:
    """How an open event stream re-runs the key check of its request.

    Attributes:
        check: Runs the key check again and returns how many seconds it holds from then on;
            raises when the key no longer reaches the route.
        due_at: Event loop time at which the request's own key check stops holding.
    """

    check: Callable[[], Awaitable[float]]
    due_at: float


async def rechecked_frames(
    frames: AsyncIterator[bytes], *, recheck: StreamRecheck, number_error_event: bool = False
) -> AsyncGenerator[bytes, None]:
    """Relay ``frames``, re-running the key check each time the last one stops holding.

    The check runs on a timer, so a quiet stream is checked too, and a due check always
    runs before the next frame is sent. A failed check, whatever its cause, ends the
    stream with one ``error`` frame in the HTTP error shape, and so does a failure of
    ``frames``. An access error that fails the check is noted as the request's refusal. One
    pending ``anext`` is kept across checks, because cancelling it would finalize the source
    generator.

    Args:
        frames: The stream's encoded frames.
        recheck: How the stream re-runs its key check, and when the first run is due.
        number_error_event: Give the ``error`` frame the next event ID. Only for a stream
            numbered by delivery order from 1, as in ``bounded_sse_frames``.

    Yields:
        bytes: Each frame of ``frames``, and the ``error`` frame of a failure last.
    """
    loop = asyncio.get_running_loop()
    due = recheck.due_at
    event_ids = itertools.count(1) if number_error_event else itertools.repeat(None)
    next_id = next(event_ids)
    pending: asyncio.Future[bytes] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(anext(frames))
            await asyncio.wait({pending}, timeout=max(due - loop.time(), 0))
            if loop.time() >= due:
                try:
                    holds_for = await recheck.check()
                    due = loop.time() + holds_for
                except Exception as exc:  # noqa: BLE001 - any failed check ends the stream closed
                    yield _refusal_frame(exc, event_id=next_id)
                    return
            if not pending.done():
                continue
            finished, pending = pending, None
            try:
                frame = finished.result()
            except StopAsyncIteration:
                return
            except Exception as exc:  # noqa: BLE001 - any failed source ends the stream in-band
                yield _error_frame("api.stream_failed", exc, event_id=next_id)
                return
            next_id = next(event_ids)
            yield frame
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        aclose = getattr(frames, "aclose", None)
        if aclose is not None:
            await aclose()


def _refusal_frame(error: Exception, *, event_id: int | None) -> bytes:
    """Note and log a failed key check, and return the stream's last ``error`` frame."""
    note_refusal(error)
    return _error_frame("api.stream_access_ended", error, event_id=event_id)


def _error_frame(event: str, error: Exception, *, event_id: int | None) -> bytes:
    """Log why a stream ends as ``event``, and return its last ``error`` frame."""
    kind = FailureKind.CLASSIFIED if isinstance(error, HarborError) else FailureKind.UNEXPECTED
    log_failure(logger, event, error, kind)
    body = error_body(error)
    return sse_frame("error", {"code": body.code, "message": body.message}, event_id=event_id)


async def bounded_sse_frames(
    frames: AsyncGenerator[bytes, None],
    *,
    timeout_seconds: float,
    error_message: str,
    number_timeout_event: bool = False,
    terminal_events: tuple[str, ...] = (),
) -> AsyncIterator[bytes]:
    """Relay ``frames`` until they end or ``timeout_seconds`` of wall-clock elapse.

    HTTP status is fixed once the first frame is on the wire, so a stream that
    outlives its budget must end with exactly one in-band terminal ``error``
    frame rather than a truncated body. The timeout wraps each ``__anext__``
    on its own, never the ``yield``. ``asyncio.timeout`` turns its cancellation
    into ``TimeoutError`` only inside the guarded block, and while this generator
    is suspended at ``yield`` the task is awaiting the transport's ``send``. Time
    spent there still counts against the deadline through the remaining-time check.

    A declared terminal event ends iteration immediately after its frame is
    delivered. Backpressure while sending that final frame must not turn an
    already completed response into a second timeout error.

    Args:
        frames: The stream's encoded frames.
        timeout_seconds: The stream's wall-clock budget.
        error_message: Message of the ``error`` frame sent when the budget runs out.
        number_timeout_event: Give that frame the next event ID. Only for a stream numbered
            by delivery order from 1; a timeout must never advance a durable replay cursor
            such as ingestion's ``Last-Event-ID``.
        terminal_events: Event names after which the stream ends.

    Yields:
        bytes: Each frame of ``frames``, or the deadline's ``error`` frame last.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    next_id = 1 if number_timeout_event else None
    terminal_prefixes = tuple(f"event: {name}\n".encode() for name in terminal_events)
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            try:
                async with asyncio.timeout(remaining):
                    frame = await anext(frames)
            except StopAsyncIteration:
                return
            if next_id is not None:
                next_id += 1
            yield frame
            if _names_a_terminal_event(frame, terminal_prefixes):
                return
    except TimeoutError:
        logger.warning("SSE stream exceeded its %.0fs server deadline", timeout_seconds)
        yield sse_frame(
            "error",
            {"code": STREAM_DEADLINE_ERROR_CODE, "message": error_message},
            event_id=next_id,
        )
    finally:
        await frames.aclose()


def _names_a_terminal_event(frame: bytes, terminal_prefixes: tuple[bytes, ...]) -> bool:
    """Whether ``frame``'s event name is one of ``terminal_prefixes``, past an ``id:`` line."""
    body = frame
    if body.startswith(b"id: "):
        newline = body.find(b"\n")
        if newline != -1:
            body = body[newline + 1 :]
    return body.startswith(terminal_prefixes)


async def with_heartbeat(
    frames: AsyncIterator[bytes], *, interval_seconds: float
) -> AsyncIterator[bytes]:
    """Relay ``frames``, and send a ``: ping`` comment on each quiet interval.

    A ping goes out whenever no frame arrived for ``interval_seconds``. One pending
    ``anext`` is kept across timeouts, because cancelling it would finalize the source
    generator.

    Args:
        frames: The stream's encoded frames.
        interval_seconds: Longest quiet time before a ping.

    Yields:
        bytes: Each frame of ``frames``, with pings between them.
    """
    pending: asyncio.Future[bytes] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(anext(frames))
            done, _ = await asyncio.wait({pending}, timeout=interval_seconds)
            if not done:
                yield b": ping\n\n"
                continue
            future, pending = pending, None
            try:
                frame = future.result()
            except StopAsyncIteration:
                return
            yield frame
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        aclose = getattr(frames, "aclose", None)
        if aclose is not None:
            await aclose()
