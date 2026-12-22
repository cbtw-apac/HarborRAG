"""Engines and the session factory of the control-plane database, for each of its logins.

The owner login and the MCP reader login share ``create_control_plane_engine``, and their
callers choose the pool. The read-only search login has ``create_access_engine``, which fixes
every option.
Runtime passes each login's DSN; SQLite runs through aiosqlite, PostgreSQL through asyncpg.
"""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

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
ACCESS_POOL_SIZE = 5
ACCESS_MAX_OVERFLOW = 5
ACCESS_POOL_RECYCLE_SECONDS = 1800
"""Age in seconds after which a pooled access connection is replaced at its next checkout.

It bounds how long a connection can sit in the pool, so a failover or an idle-connection
drop leaves fewer stale connections to fail a lookup each. Replacing one costs a connect,
never a round trip on the lookups in between, which a ping on every checkout would.
"""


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


def create_access_engine(dsn: str, *, lookup_timeout: timedelta) -> AsyncEngine:
    """Create the engine the permission lookups run on.

    Connections run in autocommit, so no BEGIN or ROLLBACK surrounds a lookup. On
    PostgreSQL each new session gets ``statement_timeout`` equal to ``lookup_timeout``,
    is read-only by default and has ``search_path`` set to ``public``, all set once per
    connection rather than per lookup. The fixed ``search_path`` outranks the login's
    own setting, so the login cannot put tables of its own before the access tables.
    Checkouts are not pinged: a stale pooled connection fails one lookup as unavailable,
    which fails closed. A pooled connection older than ``ACCESS_POOL_RECYCLE_SECONDS`` is
    replaced at its next checkout.

    Args:
        dsn: Database URL of the read-only login; may hold its password.
        lookup_timeout: Longest one lookup may take; PostgreSQL rounds it up to whole
            milliseconds.

    Returns:
        A pooled engine on PostgreSQL, the control plane's SQLite engine otherwise.
    """
    connect_args: dict[str, Any] = {}
    if sa.make_url(dsn).get_backend_name() == "postgresql":
        milliseconds = max(1, math.ceil(lookup_timeout.total_seconds() * 1000))
        connect_args["server_settings"] = {
            "statement_timeout": str(milliseconds),
            "default_transaction_read_only": "on",
            "search_path": "public",
        }
    engine = create_control_plane_engine(
        dsn,
        pool_size=ACCESS_POOL_SIZE,
        max_overflow=ACCESS_MAX_OVERFLOW,
        pool_recycle=ACCESS_POOL_RECYCLE_SECONDS,
        connect_args=connect_args,
    )
    return engine.execution_options(isolation_level="AUTOCOMMIT")


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory the repositories share; commits are per-repo-call."""
    return async_sessionmaker(engine, expire_on_commit=False)
