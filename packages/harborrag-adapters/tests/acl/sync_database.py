"""Blocking access to a test database on SQLite or PostgreSQL, for tests that also run Alembic.

Alembic starts its own event loop, so a test that migrates cannot await. PostgreSQL is
reached through asyncpg only, so its engine runs on a private event loop that this class
drives. Every statement runs and commits in its own transaction.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Sequence
from typing import TypeVar

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

_Result = TypeVar("_Result")

_SQLITE_SYNC_DRIVER = "sqlite"


def _enforce_foreign_keys(dbapi_connection: sqlite3.Connection, connection_record: object) -> None:
    """Turn on foreign keys, which SQLite leaves off for every new connection."""
    del connection_record
    dbapi_connection.execute("PRAGMA foreign_keys=ON")


class SyncDatabase:
    """One test database, written and read without ``await``.

    Args:
        url: The database URL with its async driver, as the migration runner takes it.
        enforce_foreign_keys: Turn on SQLite foreign keys, as the application does;
            migrations leave them off. PostgreSQL always enforces them.
    """

    def __init__(self, url: sa.URL, *, enforce_foreign_keys: bool = False) -> None:
        self._dsn = url.render_as_string(hide_password=False)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._async_engine: AsyncEngine | None = None
        self._engine: sa.Engine | None = None
        if url.get_backend_name() == "sqlite":
            self._engine = sa.create_engine(
                url.set(drivername=_SQLITE_SYNC_DRIVER), poolclass=NullPool
            )
            if enforce_foreign_keys:
                sa.event.listen(self._engine, "connect", _enforce_foreign_keys)
        else:
            self._loop = asyncio.new_event_loop()
            self._async_engine = create_async_engine(url, poolclass=NullPool)

    @property
    def dsn(self) -> str:
        """The URL with its password, in the form the migration runner takes."""
        return self._dsn

    @property
    def is_postgres(self) -> bool:
        """Whether the database is PostgreSQL."""
        return self._async_engine is not None

    def execute(
        self, statement: str | sa.Executable, parameters: dict[str, object] | None = None
    ) -> list[tuple[object, ...]]:
        """Run one statement in its own transaction and return its rows, if it has any."""
        executable = sa.text(statement) if isinstance(statement, str) else statement

        def run(connection: sa.Connection) -> list[tuple[object, ...]]:
            result = connection.execute(executable, parameters)
            return [tuple(row) for row in result] if result.returns_rows else []

        return self._in_transaction(run)

    def reflect(self, tables: Sequence[str]) -> sa.MetaData:
        """Return metadata holding only the named tables, read from the database."""
        metadata = sa.MetaData()
        self._in_transaction(lambda connection: metadata.reflect(connection, only=list(tables)))
        return metadata

    def inspect(self, read: Callable[[sa.Inspector], _Result]) -> _Result:
        """Return what ``read`` finds with an inspector of the database."""
        return self._in_transaction(lambda connection: read(sa.inspect(connection)))

    def close(self) -> None:
        """Release the engine and, on PostgreSQL, the private event loop."""
        if self._engine is not None:
            self._engine.dispose()
        if self._loop is not None and self._async_engine is not None:
            self._loop.run_until_complete(self._async_engine.dispose())
            self._loop.close()

    def _in_transaction(self, work: Callable[[sa.Connection], _Result]) -> _Result:
        """Run ``work`` on a connection inside a transaction that commits when it returns."""
        if self._engine is not None:
            with self._engine.begin() as connection:
                return work(connection)
        assert self._loop is not None
        assert self._async_engine is not None
        return self._loop.run_until_complete(self._async_in_transaction(self._async_engine, work))

    @staticmethod
    async def _async_in_transaction(
        engine: AsyncEngine, work: Callable[[sa.Connection], _Result]
    ) -> _Result:
        """Run ``work`` through ``run_sync`` on a connection of ``engine``, then commit."""
        async with engine.begin() as connection:
            return await connection.run_sync(work)
