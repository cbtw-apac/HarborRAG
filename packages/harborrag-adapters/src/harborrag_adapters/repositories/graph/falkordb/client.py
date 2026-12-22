"""FalkorDB client that owns the connection and translates redis outages.

Only redis connection and timeout errors are translated, including those raised while the
vendor client is built. Redis ``ResponseError`` passes through, because provisioning tells
"already exists" apart by its message.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Protocol

from harborrag_adapters.repositories.errors import (
    MissingOptionalDependencyError,
    StorageErrorContext,
    StorageFailure,
    storage_failure_error,
)
from harborrag_adapters.repositories.lifecycle import AsyncLifecycle
from harborrag_core.storage import StorageFamily

try:
    from falkordb.asyncio import FalkorDB
except ImportError:  # pragma: no cover - optional dependency
    FalkorDB = None

_RedisConnectionError: Any
_RedisTimeoutError: Any
try:
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError
except ImportError:  # pragma: no cover - installed with falkordb
    _RedisConnectionError = _RedisTimeoutError = ()
else:
    _RedisConnectionError = RedisConnectionError
    _RedisTimeoutError = RedisTimeoutError


class _VendorGraph(Protocol):
    """The calls made on the vendor's asynchronous graph handle."""

    async def query(self, q: str, params: dict[str, object] | None = None) -> object: ...

    async def ro_query(
        self, q: str, params: dict[str, object] | None = None, timeout: int | None = None
    ) -> object: ...

    async def delete(self) -> None: ...


class _VendorDatabase(Protocol):
    """The calls made on the vendor's asynchronous database client."""

    def select_graph(self, graph_id: str) -> _VendorGraph: ...

    async def list_graphs(self) -> list[str]: ...

    async def execute_command(self, *args: object) -> object: ...


class FalkorDBClient(AsyncLifecycle):
    """Owns the official asynchronous FalkorDB client and selected graph.

    Args:
        host: FalkorDB host name or address.
        port: FalkorDB port.
        username: Login name; None for the default user.
        password: Login password; None when the server needs none.
        graph_name: Graph key every query runs against.
        ssl: Whether the connection uses TLS.
        max_connections: Connections in the pool, also the number of concurrent operations.
        connect_timeout_seconds: Time allowed to open a connection.
        operation_timeout_seconds: Time allowed for one command on an open connection.
    """

    def __init__(  # noqa: PLR0913 - mirrors provider connection configuration
        self,
        *,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        graph_name: str,
        ssl: bool,
        max_connections: int,
        connect_timeout_seconds: float,
        operation_timeout_seconds: float,
    ) -> None:
        if FalkorDB is None:
            raise MissingOptionalDependencyError("FalkorDB")
        self._connection = {
            "host": host,
            "port": port,
            "username": username,
            "password": password,
            "ssl": ssl,
            "max_connections": max_connections,
            "socket_connect_timeout": connect_timeout_seconds,
            "socket_timeout": operation_timeout_seconds,
        }
        self._graph_name = graph_name
        self._operation_timeout_ms = max(1, round(operation_timeout_seconds * 1000))
        self._operation_slots = asyncio.BoundedSemaphore(max_connections)
        self._database: _VendorDatabase | None = None
        self._graph: _VendorGraph | None = None

    @property
    def operation_timeout_ms(self) -> int:
        """The configured time limit of one operation in milliseconds: the socket timeout."""
        return self._operation_timeout_ms

    @property
    def backend(self) -> str:
        """The backend name storage errors report."""
        return "falkordb"

    @property
    def raw(self) -> _VendorDatabase:
        """The connected vendor client; raises ``RuntimeError`` before ``connect``."""
        if self._database is None:
            raise RuntimeError("FalkorDB client is not connected")
        return self._database

    @property
    def graph(self) -> _VendorGraph:
        """The selected vendor graph; raises ``RuntimeError`` before ``connect``."""
        if self._graph is None:
            raise RuntimeError("FalkorDB client is not connected")
        return self._graph

    async def connect(self) -> None:
        """Build the vendor client, select the graph and ping it; a no-op once connected.

        Building the vendor client already talks to the server, so it runs inside the
        same translation as every other call. A failed ping closes the client again.

        Raises:
            HarborStorageConnectionError: The server refused or dropped the connection.
            HarborStorageTimeoutError: The server did not answer in time.
        """
        if self._database is None:
            kwargs = {key: value for key, value in self._connection.items() if value is not None}
            with self._translated("connect"):
                database = FalkorDB(**kwargs)
            self._database = database
            self._graph = database.select_graph(self._graph_name)
            try:
                await self.ping()
            except BaseException:
                await self.close()
                raise

    async def close(self) -> None:
        """Close the vendor client and forget the graph; a no-op when not connected."""
        if self._database is not None:
            close = getattr(self._database, "aclose", None)
            if close is None:
                connection = getattr(self._database, "connection", None)
                close = getattr(connection, "aclose", None) or getattr(connection, "close", None)
            if close is not None:
                result = close()
                if inspect.isawaitable(result):
                    await result
            self._database = None
            self._graph = None

    async def ping(self) -> None:
        """Check that the server answers.

        Sends PING when the vendor client offers it, because reader credentials may run
        PING but not the tenant-wide GRAPH.LIST. Otherwise lists the graphs.
        """
        async with self._operation_slots:
            execute = getattr(self.raw, "execute_command", None)
            with self._translated("ping"):
                if execute is not None:
                    await execute("PING")
                else:
                    await self.raw.list_graphs()

    async def write(
        self, statement: str, parameters: Mapping[str, Any], *, timeout_ms: int | None = None
    ) -> object:
        """Execute one parameterized FalkorDB write query.

        Args:
            statement: Cypher statement; every value travels in ``parameters``.
            parameters: Values of the statement's parameters.
            timeout_ms: Time limit of this query in milliseconds; None keeps the server's.

        Returns:
            The vendor's query result.
        """
        limit = {} if timeout_ms is None else {"timeout": timeout_ms}
        async with self._operation_slots:
            with self._translated("write"):
                return await self.graph.query(statement, params=dict(parameters), **limit)

    async def read(
        self, statement: str, parameters: Mapping[str, Any], *, timeout_ms: int | None = None
    ) -> object:
        """Execute one parameterized FalkorDB read-only query.

        Without ``timeout_ms`` the server's own read limit applies, 1 s by default.

        Args:
            statement: Cypher statement; every value travels in ``parameters``.
            parameters: Values of the statement's parameters.
            timeout_ms: Time limit of this query in milliseconds; None keeps the server's.

        Returns:
            The vendor's query result.
        """
        limit = {} if timeout_ms is None else {"timeout": timeout_ms}
        async with self._operation_slots:
            with self._translated("read"):
                return await self.graph.ro_query(statement, params=dict(parameters), **limit)

    @contextmanager
    def _translated(self, operation: str) -> Iterator[None]:
        """Raise a redis connection or timeout error as a transient storage error."""
        try:
            yield
        except _RedisTimeoutError as error:
            raise storage_failure_error(StorageFailure.TIMEOUT, self._context(operation)) from error
        except _RedisConnectionError as error:
            raise storage_failure_error(
                StorageFailure.UNAVAILABLE, self._context(operation)
            ) from error

    def _context(self, operation: str) -> StorageErrorContext:
        return StorageErrorContext(
            family=StorageFamily.GRAPH,
            backend=self.backend,
            instance_name=self._graph_name,
            operation=operation,
        )

    async def create_unique_node_constraint(
        self,
        *,
        label: str,
        properties: tuple[str, ...],
    ) -> object:
        """Create a native FalkorDB unique-node constraint."""
        if not label or not properties:
            raise ValueError("constraint label and properties must be non-empty")
        async with self._operation_slots:
            with self._translated("create_unique_node_constraint"):
                return await self.raw.execute_command(
                    "GRAPH.CONSTRAINT",
                    "CREATE",
                    self._graph_name,
                    "UNIQUE",
                    "NODE",
                    label,
                    "PROPERTIES",
                    len(properties),
                    *properties,
                )

    async def drop_unique_node_constraint(
        self,
        *,
        label: str,
        properties: tuple[str, ...],
    ) -> object:
        """Drop a native FalkorDB unique-node constraint."""
        if not label or not properties:
            raise ValueError("constraint label and properties must be non-empty")
        async with self._operation_slots:
            with self._translated("drop_unique_node_constraint"):
                return await self.raw.execute_command(
                    "GRAPH.CONSTRAINT",
                    "DROP",
                    self._graph_name,
                    "UNIQUE",
                    "NODE",
                    label,
                    "PROPERTIES",
                    len(properties),
                    *properties,
                )
