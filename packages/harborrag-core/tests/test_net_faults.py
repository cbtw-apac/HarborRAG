"""The network fault helpers: a silent listener, a proxy that goes silent, one a test cuts.

Every socket is on 127.0.0.1, so the tests need no service.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from harborrag_core.testing import net_faults
from harborrag_core.testing.net_faults import CuttableTcpProxy, SilentProxy, SilentServer

pytestmark = [pytest.mark.chaos, pytest.mark.acl, pytest.mark.asyncio]

LOOPBACK = "127.0.0.1"
CUT_SECONDS = 0.5
"""How soon an open stream must see the cut."""
SILENT_READ_SECONDS = 0.2
READ_SIZE = 1024
GUARD_SECONDS = 2.0
"""Bounds every other read, so a broken proxy fails the test instead of hanging it."""


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Send every byte back until the peer closes."""
    with contextlib.suppress(ConnectionError):
        while data := await reader.read(READ_SIZE):
            writer.write(data)
            await writer.drain()
    writer.close()


@asynccontextmanager
async def _echo_server() -> AsyncIterator[int]:
    """Yield the port of an echo server on 127.0.0.1, closed afterwards."""
    server = await asyncio.start_server(_echo, LOOPBACK, 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


@asynccontextmanager
async def _connected(port: int) -> AsyncIterator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    """Yield a stream to ``port`` on 127.0.0.1, closed afterwards."""
    reader, writer = await asyncio.open_connection(LOOPBACK, port)
    try:
        yield reader, writer
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def _round_trip(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes:
    """Send a message and return what comes back."""
    message = secrets.token_bytes(16)
    writer.write(message)
    await writer.drain()
    async with asyncio.timeout(GUARD_SECONDS):
        return await reader.readexactly(len(message))


@dataclass(frozen=True)
class _HeldHandlers:
    """Events that hold every listener's handler once it has accepted a connection.

    Attributes:
        accepted: Set when a listener has accepted a connection and called its handler.
        released: Set it to let the held handlers go on.
    """

    accepted: asyncio.Event
    released: asyncio.Event


def _hold_handlers(monkeypatch: pytest.MonkeyPatch) -> _HeldHandlers:
    """Make each listener started from now on hold its handler until ``released`` is set.

    This puts a connection that a listener accepted before a change, but handles after it,
    in a test's hands, with no timing involved.
    """
    held = _HeldHandlers(asyncio.Event(), asyncio.Event())
    start_server = asyncio.start_server

    async def holding_start_server(
        callback: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
        host: str,
        port: int,
    ) -> asyncio.Server:
        async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            held.accepted.set()
            await held.released.wait()
            await callback(reader, writer)

        return await start_server(hold, host, port)

    monkeypatch.setattr(asyncio, "start_server", holding_start_server)
    return held


def _fault_helper_tasks() -> list[asyncio.Task[Any]]:
    """Return the unfinished tasks that run code of the fault helpers' module."""
    return [
        task
        for task in asyncio.all_tasks()
        if not task.done() and task.get_coro().cr_code.co_filename == net_faults.__file__
    ]


async def _read_after_cut(reader: asyncio.StreamReader) -> bytes:
    """Read once within ``CUT_SECONDS``; a reset reads as no bytes."""
    try:
        async with asyncio.timeout(CUT_SECONDS):
            return await reader.read(READ_SIZE)
    except ConnectionResetError:
        return b""


async def test_proxy_forwards_bytes_both_ways() -> None:
    """Bytes sent through the proxy reach the echo server, and its answer comes back."""
    async with _echo_server() as upstream, CuttableTcpProxy(LOOPBACK, upstream) as proxy:
        async with _connected(proxy.port) as (reader, writer):
            message = secrets.token_bytes(16)
            writer.write(message)
            await writer.drain()
            async with asyncio.timeout(GUARD_SECONDS):
                echoed = await reader.readexactly(len(message))

    assert echoed == message


async def test_cut_aborts_open_connections_and_refuses_new_ones() -> None:
    """A cut resets an open stream at once and refuses the next connection.

    Mutants killed: a cut that only stops accepting, so a pooled connection keeps reading
    and hides a store outage; and a cut that keeps accepting, so a pool reconnects through
    a store that is meant to be down.
    """
    async with _echo_server() as upstream, CuttableTcpProxy(LOOPBACK, upstream) as proxy:
        async with _connected(proxy.port) as (reader, writer):
            await _round_trip(reader, writer)
            async with asyncio.timeout(GUARD_SECONDS):
                await proxy.cut()
            after_cut = await _read_after_cut(reader)
        with pytest.raises(ConnectionRefusedError):
            await asyncio.open_connection(LOOPBACK, proxy.port)

    assert after_cut == b""


async def test_cut_resets_a_connection_accepted_before_it_and_handled_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection the listener accepted just before a cut, but handled after it, is reset.

    The listener's callback is held once a connection is accepted. The cut is scheduled
    before the callback is released, and asyncio runs ready callbacks in the order they were
    scheduled, so the cut closes the listener before the handler goes on. No timing decides
    the order.

    Mutant killed: the handler reads the cut count when it starts instead of when its
    listener accepted, so the connection is forwarded after the cut and a pooled connection
    hides the store outage.
    """
    async with _echo_server() as upstream:
        held = _hold_handlers(monkeypatch)
        async with CuttableTcpProxy(LOOPBACK, upstream) as proxy:
            async with _connected(proxy.port) as (reader, writer):
                async with asyncio.timeout(GUARD_SECONDS):
                    await held.accepted.wait()
                cut = asyncio.create_task(proxy.cut())
                held.released.set()
                with contextlib.suppress(ConnectionError):
                    writer.write(b"ping")
                    await writer.drain()
                after_cut = await _read_after_cut(reader)
                finished, _ = await asyncio.wait({cut}, timeout=GUARD_SECONDS)

    assert after_cut == b""
    assert cut in finished


async def test_leaving_the_silent_server_closes_a_connection_it_handles_while_stopping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection whose handler only starts while the server stops is closed, so leaving returns.

    The handler is held as in the cut test above, and released after leaving has begun.
    Mutant killed: a handler that leaves its connection open when it ends, so the listener
    waits for that connection forever and leaving the server hangs.
    """
    held = _hold_handlers(monkeypatch)
    server = await SilentServer().__aenter__()
    async with _connected(server.port):
        async with asyncio.timeout(GUARD_SECONDS):
            await held.accepted.wait()
        leaving = asyncio.create_task(server.__aexit__(None, None, None))
        held.released.set()
        finished, _ = await asyncio.wait({leaving}, timeout=GUARD_SECONDS)

    assert leaving in finished


async def test_leaving_the_proxy_leaves_no_task_running() -> None:
    """Leaving the proxy with a connection open cancels and awaits its handler tasks.

    Mutant killed: a cut that aborts the transports but leaves the handler tasks running,
    so they outlive the proxy.
    """
    async with _echo_server() as upstream:
        async with CuttableTcpProxy(LOOPBACK, upstream) as proxy:
            reader, writer = await asyncio.open_connection(LOOPBACK, proxy.port)
            await _round_trip(reader, writer)
        left = _fault_helper_tasks()
        writer.close()

    assert left == []


async def test_leaving_the_silent_proxy_leaves_no_task_running() -> None:
    """Leaving a silent proxy, or a silent server, cancels and awaits its handler tasks.

    The round trip shows the handler runs before the block is left. Mutant killed: closing
    the connections and the listener without awaiting the handlers, which outlive them.
    """
    async with _echo_server() as upstream:
        async with SilentProxy(upstream) as proxy:
            reader, writer = await asyncio.open_connection(LOOPBACK, proxy.port)
            await _round_trip(reader, writer)
        left = _fault_helper_tasks()
        writer.close()

    assert left == []


async def test_restore_accepts_connections_again() -> None:
    """After a restore, a new connection on the same port reaches the upstream again."""
    async with _echo_server() as upstream, CuttableTcpProxy(LOOPBACK, upstream) as proxy:
        port = proxy.port
        await proxy.cut()
        await proxy.restore()
        async with _connected(proxy.port) as (reader, writer):
            message = secrets.token_bytes(16)
            writer.write(message)
            await writer.drain()
            async with asyncio.timeout(GUARD_SECONDS):
                echoed = await reader.readexactly(len(message))

    assert proxy.port == port
    assert echoed == message


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param(
            "postgresql+asyncpg://u:p@db:5432/x?ssl=off",
            "postgresql+asyncpg://u:p@127.0.0.1:{port}/x?ssl=off",
            id="postgres",
        ),
        pytest.param("http://qdrant:6333", "http://127.0.0.1:{port}", id="no_user"),
        pytest.param("redis://[::1]:6379/0", "redis://127.0.0.1:{port}/0", id="ipv6"),
    ],
)
async def test_url_for_replaces_only_host_and_port(url: str, expected: str) -> None:
    """The proxied URL keeps the scheme, user, password, path and query."""
    async with CuttableTcpProxy(LOOPBACK, 1) as proxy:
        proxied = proxy.url_for(url)

    assert proxied == expected.format(port=proxy.port)


async def test_proxy_repr_holds_no_password() -> None:
    """Neither the proxy's repr nor its state keeps a URL it rewrote.

    Mutant killed: ``url_for`` keeping the URL on the proxy, which a failing test's report
    of its locals would print with the password.
    """
    password = secrets.token_urlsafe(16)
    async with CuttableTcpProxy(LOOPBACK, 1) as proxy:
        proxy.url_for(f"postgresql+asyncpg://acl:{password}@db:5432/acl")

        assert password not in repr(proxy)
        assert password not in repr(vars(proxy))


async def test_silent_proxy_forwards_until_silent_and_again_after_resume() -> None:
    """The silent proxy forwards, then drops every byte, then forwards a new connection."""
    async with _echo_server() as upstream, SilentProxy(upstream) as proxy:
        async with _connected(proxy.port) as (reader, writer):
            forwarded = await _round_trip(reader, writer)
            proxy.go_silent()
            writer.write(b"ping")
            await writer.drain()
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(SILENT_READ_SECONDS):
                    await reader.read(READ_SIZE)
        proxy.resume()
        async with _connected(proxy.port) as (reader, writer):
            resumed = await _round_trip(reader, writer)

    assert len(forwarded) == len(resumed) > 0


async def test_silent_server_accepts_and_never_replies() -> None:
    """A connection to the silent server opens, and a read waits until its timeout."""
    async with SilentServer() as server, _connected(server.port) as (reader, writer):
        writer.write(b"ping")
        await writer.drain()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(SILENT_READ_SECONDS):
                await reader.read(READ_SIZE)
