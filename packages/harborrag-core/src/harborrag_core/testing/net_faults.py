"""Network faults for tests: a listener that never answers, and proxies that fail on demand.

Test support only, standard library only, and every socket listens on 127.0.0.1. Nothing
here logs or keeps a URL, since a store URL carries its password. Leaving any of them
cancels and awaits its handler tasks, so none outlives it.

Typical usage example:

    async with CuttableTcpProxy("127.0.0.1", 5432) as proxy:
        engine = create_access_engine(proxy.url_for(search_url), lookup_timeout=timeout)
        await proxy.cut()
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from types import TracebackType
from typing import Self
from urllib.parse import urlsplit, urlunsplit

READ_SIZE = 65536
LOOPBACK = "127.0.0.1"


class SilentServer:
    """A listener on 127.0.0.1 that accepts every connection and never sends a byte.

    A client waits for the first reply until its own timeout fires. Leaving the
    ``async with`` block closes every accepted connection, then the listener.
    """

    def __init__(self) -> None:
        """Prepare to track accepted connections until the server shuts down."""
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._released = asyncio.Event()
        self._handlers: set[asyncio.Task[object]] = set()

    @property
    def port(self) -> int:
        """The port the listener was given."""
        if self._server is None:
            raise RuntimeError("the server is not running")
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    async def __aenter__(self) -> Self:
        """Start listening on a free port."""
        self._server = await asyncio.start_server(self._handle, LOOPBACK, 0)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop listening, close every accepted connection and await every handler."""
        del exc_type, exc, traceback
        self._released.set()
        if self._server is not None:
            self._server.close()
        for writer in self._writers:
            writer.close()
        await _cancel_and_await(self._handlers)
        if self._server is not None:
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve one connection as a handler task that leaving the server awaits.

        The connection is closed when the handler ends, so one accepted as the server
        stops does not keep the listener from closing.
        """
        async with _tracked(self._handlers):
            try:
                await self._serve(reader, writer)
            finally:
                writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Keep a connection open, silent, until the server stops."""
        del reader
        self._writers.append(writer)
        await self._released.wait()


class SilentProxy(SilentServer):
    """A loopback proxy to one upstream that turns into a ``SilentServer`` on demand.

    Until ``go_silent`` it forwards bytes both ways. After it, it drops every byte on the
    open connections and accepts new ones without answering, so a query already sent, or
    a cancel request for it, never gets a reply. ``resume`` forwards new connections again;
    a connection accepted while silent stays silent.

    Args:
        upstream_port: Port of the upstream to forward to.
        upstream_host: Host to forward to. The listener stays on loopback.
    """

    def __init__(self, upstream_port: int, *, upstream_host: str = LOOPBACK) -> None:
        """Forward traffic to the upstream until the test requests silence."""
        super().__init__()
        self._upstream_host = upstream_host
        self._upstream_port = upstream_port
        self._silent = False

    def go_silent(self) -> None:
        """Stop answering, on open connections and on new ones."""
        self._silent = True

    def resume(self) -> None:
        """Forward new connections again, as a store that has recovered does."""
        self._silent = False

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Forward a connection to the upstream, or hold it silent once the proxy is."""
        if self._silent:
            await super()._serve(reader, writer)
            return
        self._writers.append(writer)
        upstream_reader, upstream_writer = await asyncio.open_connection(
            self._upstream_host, self._upstream_port
        )
        self._writers.append(upstream_writer)
        try:
            await asyncio.gather(
                self._pipe(reader, upstream_writer), self._pipe(upstream_reader, writer)
            )
        finally:
            upstream_writer.close()

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Copy bytes until either side closes, dropping them once the proxy is silent."""
        with contextlib.suppress(ConnectionError):
            while data := await reader.read(READ_SIZE):
                if not self._silent:
                    writer.write(data)
                    await writer.drain()


class CuttableTcpProxy:
    """A TCP proxy on 127.0.0.1 to one upstream, which a test can cut and restore.

    ``cut`` aborts both legs of every open connection, so a client sees a reset at once
    rather than a hang, and closes the listener, so a new connection is refused. Each
    listener tags its connections with the cut count when it starts, so a connection it
    accepted before a cut is reset even when its handler only starts after the cut. A
    connection the kernel queues in the instant the listener closes can be left unanswered
    by asyncio until it is garbage collected; it never reaches the upstream either.
    ``restore`` listens on the same port again. The proxy keeps no URL: ``url_for``
    rewrites one without storing it, and the repr names only hosts and ports.

    Args:
        upstream_host: Host the proxy forwards to.
        upstream_port: Port the proxy forwards to.
    """

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        """Prepare a proxy that can drop active connections and reuse its port."""
        self._upstream_host = upstream_host
        self._upstream_port = upstream_port
        self._server: asyncio.Server | None = None
        self._port: int | None = None
        self._open: set[asyncio.WriteTransport] = set()
        self._handlers: set[asyncio.Task[object]] = set()
        self._cuts = 0
        self._held_reply: asyncio.Event | None = None

    def __repr__(self) -> str:
        """Name the upstream and the listening port, and nothing else."""
        return (
            f"CuttableTcpProxy(upstream={self._upstream_host}:{self._upstream_port}, "
            f"port={self._port})"
        )

    @property
    def port(self) -> int:
        """The port the proxy listens on, the same after a cut and a restore."""
        if self._port is None:
            raise RuntimeError("the proxy has not started")
        return self._port

    def url_for(self, url: str) -> str:
        """Return ``url`` with its host and port replaced by the proxy's.

        Args:
            url: A service URL; its scheme, user, password, path and query are kept.

        Returns:
            The same URL pointing at ``127.0.0.1:<port>``.
        """
        parts = urlsplit(url)
        userinfo, at, _ = parts.netloc.rpartition("@")
        return urlunsplit(parts._replace(netloc=f"{userinfo}{at}{LOOPBACK}:{self.port}"))

    async def __aenter__(self) -> Self:
        """Start listening on a free port."""
        self._server = await self._listen(0)
        self._port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Abort every open connection and stop listening."""
        del exc_type, exc, traceback
        await self.cut()

    def hold_replies(self) -> asyncio.Event:
        """Hold server bytes until the next cut.

        Returns:
            An event set when an upstream reply reaches the proxy, before the client
            receives any of it. Wait for this event to cut an active request.
        """
        self._held_reply = asyncio.Event()
        return self._held_reply

    async def _before_reply(self) -> None:
        """Let the test cut the connection while the reply is still in flight."""
        if self._held_reply is not None:
            self._held_reply.set()
            await asyncio.Event().wait()  # cut() cancels and awaits the handler.

    async def cut(self) -> None:
        """Abort both legs of every open connection and refuse new ones until ``restore``.

        Returns once every handler task has ended and the listener is closed.
        """
        self._cuts += 1
        self._held_reply = None
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for transport in list(self._open):
            transport.abort()
        self._open.clear()
        await _cancel_and_await(self._handlers)
        if server is not None:
            await server.wait_closed()

    async def restore(self) -> None:
        """Accept and forward new connections on the same port again."""
        if self._server is None:
            self._server = await self._listen(self.port)

    async def _listen(self, port: int) -> asyncio.Server:
        """Start a listener whose connections carry the cut count of the moment it starts."""
        return await asyncio.start_server(
            functools.partial(self._handle, self._cuts), LOOPBACK, port
        )

    async def _handle(
        self, cuts: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Reset a connection a cut came after, else forward it as a tracked handler task."""
        if cuts != self._cuts:
            writer.transport.abort()
            return
        async with _tracked(self._handlers):
            await self._serve(cuts, reader, writer)

    async def _serve(
        self, cuts: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Forward one connection until either side closes or the proxy is cut."""
        self._open.add(writer.transport)
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                self._upstream_host, self._upstream_port
            )
        except OSError:
            writer.transport.abort()
            self._open.discard(writer.transport)
            return
        legs = (writer.transport, upstream_writer.transport)
        if cuts != self._cuts:
            for leg in legs:
                leg.abort()
            return
        self._open.update(legs)
        try:
            await asyncio.gather(
                _pipe(reader, upstream_writer),
                _pipe(upstream_reader, writer, before_forward=self._before_reply),
            )
        finally:
            for leg in legs:
                leg.close()
            self._open.difference_update(legs)


@contextlib.asynccontextmanager
async def _tracked(handlers: set[asyncio.Task[object]]) -> AsyncIterator[None]:
    """Keep the current task in ``handlers`` while the block runs."""
    task = asyncio.current_task()
    if task is None:
        yield
        return
    handlers.add(task)
    try:
        yield
    finally:
        handlers.discard(task)


async def _cancel_and_await(handlers: Iterable[asyncio.Task[object]]) -> None:
    """Cancel every handler task and wait until each one has ended."""
    pending = list(handlers)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def _pipe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    before_forward: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Copy bytes until the reader ends, then pass the end on; a reset ends it quietly."""
    with contextlib.suppress(ConnectionError):
        while data := await reader.read(READ_SIZE):
            if before_forward is not None:
                await before_forward()
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof() and not writer.is_closing():
            writer.write_eof()
