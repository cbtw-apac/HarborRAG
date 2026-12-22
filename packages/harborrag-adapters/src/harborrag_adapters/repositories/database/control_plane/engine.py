"""Async engine + session factory for the control-plane DB (ST5).

DSN comes from HARBORRAG_CONTROL_DB_URL (composition layer); SQLite via
aiosqlite for dev, Postgres via asyncpg in production.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool, StaticPool

from harborrag_adapters.repositories.backends.sqlalchemy import enforce_sqlite_foreign_keys

DEFAULT_DSN = "sqlite+aiosqlite:///./harborrag_control.db"
_URI_FLAGS = frozenset({"true", "1"})


def is_memory_sqlite_url(url: sa.URL) -> bool:
    """Tell whether ``url`` names an in-memory SQLite database, which has no file.

    Covers no path and ``:memory:``, and the URI forms SQLite reads with ``uri=true``:
    ``file::memory:`` and any ``mode=memory`` file. Without ``uri=true`` a name such as
    ``file::memory:`` is a file on disk.

    Args:
        url: A parsed database URL of any backend.

    Returns:
        True only for an in-memory SQLite database.
    """
    if url.get_backend_name() != "sqlite":
        return False
    database = url.database or ""
    if not database or database.startswith(":memory:"):
        return True
    if str(url.query.get("uri", "")).lower() not in _URI_FLAGS:
        return False
    return database.startswith("file::memory:") or url.query.get("mode") == "memory"


def create_control_plane_engine(dsn: str = DEFAULT_DSN, **pool_options: object) -> AsyncEngine:
    """Async engine for the control-plane database.

    File-backed SQLite goes through NullPool: aiosqlite backs each connection
    with its own worker thread, and an idle *pooled* connection that outlives
    the event loop it was checked out on is a documented source of "Event
    loop is closed" errors from that thread. NullPool closes the connection
    as soon as it's released instead of holding it idle, and SQLite
    (single-writer, file-local) gets no real benefit from pooling anyway.

    In-memory SQLite (``:memory:`` and the URI forms ``is_memory_sqlite_url``
    recognises) is a different case: each new connection opens its own private,
    empty database, so NullPool would silently discard every write between
    calls. StaticPool keeps the single connection (and its data) alive for the
    engine's lifetime instead.

    Postgres (asyncpg) keeps SQLAlchemy's default pool, where connection
    reuse pays off; ``pool_options`` (``pool_size``, ``max_overflow``,
    ``pool_pre_ping`` ...) tune it for callers whose needs differ from the
    API's, and are ignored for SQLite, whose pooling is fixed above.

    Both SQLite forms enforce foreign keys, as Postgres does. Every form hides
    SQL parameters from errors and logs, since they can hold credentials.

    Args:
        dsn: Database URL; may hold a password.
        **pool_options: Pool settings for a server database; ignored for SQLite.

    Returns:
        An engine that opens no connection until first used.
    """
    if not dsn.startswith("sqlite"):
        return create_async_engine(dsn, hide_parameters=True, **pool_options)
    if is_memory_sqlite_url(sa.make_url(dsn)):
        engine = create_async_engine(
            dsn,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
            hide_parameters=True,
        )
    else:
        engine = create_async_engine(dsn, poolclass=NullPool, hide_parameters=True)
    enforce_sqlite_foreign_keys(engine)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory the repositories share; commits are per-repo-call."""
    return async_sessionmaker(engine, expire_on_commit=False)
