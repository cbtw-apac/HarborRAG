"""Stores that hang: a listener that never answers, and a proxy that goes silent mid-query."""

from __future__ import annotations

import asyncio
import contextlib
from types import TracebackType
from typing import Self

READ_SIZE = 65536


class SilentServer:
    """A listener on 127.0.0.1 that accepts every connection and never sends a byte.

    A client waits for the first reply until its own timeout fires. Leaving the
    ``async with`` block closes every accepted connection, then the listener.
    """

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._released = asyncio.Event()

    @property
    def port(self) -> int:
        """The port the listener was given."""
        if self._server is None:
            raise RuntimeError("the server is not running")
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    async def __aenter__(self) -> Self:
        """Start listening on a free port."""
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close every accepted connection and the listener."""
        del exc_type, exc, traceback
        self._released.set()
        for writer in self._writers:
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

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
        upstream_host: Host of the upstream; the proxy itself always listens on 127.0.0.1.
    """

    def __init__(self, upstream_port: int, *, upstream_host: str = "127.0.0.1") -> None:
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
        await asyncio.gather(
            self._pipe(reader, upstream_writer), self._pipe(upstream_reader, writer)
        )

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Copy bytes until either side closes, dropping them once the proxy is silent."""
        with contextlib.suppress(ConnectionError):
            while data := await reader.read(READ_SIZE):
                if not self._silent:
                    writer.write(data)
                    await writer.drain()
