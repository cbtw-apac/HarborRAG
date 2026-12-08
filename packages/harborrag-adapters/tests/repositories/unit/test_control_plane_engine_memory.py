"""In-memory SQLite URLs, plain or URI forms, keep their one connection for the engine's life."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    is_memory_sqlite_url,
)

pytestmark = pytest.mark.unit

IN_MEMORY = [
    "sqlite+aiosqlite://",
    "sqlite+aiosqlite:///:memory:",
    "sqlite+aiosqlite:///:memory:?cache=shared",
    "sqlite+aiosqlite:///file::memory:?uri=true",
    "sqlite+aiosqlite:///file:canary?mode=memory&cache=shared&uri=true",
]
NOT_IN_MEMORY = [
    "sqlite+aiosqlite:///./control.db",
    "sqlite+aiosqlite:///file::memory:",
    "sqlite+aiosqlite:///file:control.db?mode=ro&uri=true",
    "postgresql+asyncpg://search:secret@db.example.com:5432/harborrag",
]
URI_IN_MEMORY = [dsn for dsn in IN_MEMORY if "uri=true" in dsn]


@pytest.mark.parametrize("dsn", IN_MEMORY)
def test_in_memory_sqlite_urls_are_recognised(dsn: str) -> None:
    """Kills the URI forms ``file::memory:`` and ``mode=memory`` read as files on disk."""
    assert is_memory_sqlite_url(sa.make_url(dsn))


@pytest.mark.parametrize("dsn", NOT_IN_MEMORY)
def test_file_and_server_urls_are_not_in_memory(dsn: str) -> None:
    """File and server URLs are not in-memory databases.

    Kills a check that takes any ``memory`` in the URL, or ``file::memory:`` without
    ``uri=true``, which SQLite opens as a file of that name.
    """
    assert not is_memory_sqlite_url(sa.make_url(dsn))


@pytest.mark.asyncio
@pytest.mark.parametrize("dsn", URI_IN_MEMORY)
async def test_uri_in_memory_database_keeps_its_rows_between_connections(dsn: str) -> None:
    """A URI-form in-memory database keeps what one connection wrote for the next one.

    Kills the engine opening such a URL with a fresh connection per checkout, where each
    connection gets its own empty database and every write is lost.
    """
    engine = create_control_plane_engine(dsn)
    try:
        async with engine.begin() as connection:
            await connection.execute(sa.text("CREATE TABLE kept (value INTEGER)"))
            await connection.execute(sa.text("INSERT INTO kept VALUES (1)"))
        async with engine.connect() as connection:
            count = (await connection.execute(sa.text("SELECT count(*) FROM kept"))).scalar()
    finally:
        await engine.dispose()

    assert count == 1
