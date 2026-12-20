"""The SQL reader fails fast and closed when the permission store is down.

The ``chaos`` tests need no database. The mid-query and drain tests need PostgreSQL behind
a proxy, so they are ``integration``.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import secrets
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
    create_access_engine,
)
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, ProjectId, TenantId, UserId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.canary_corpus import CBTW
from harborrag_core.security.grants import Caller, CallerKind
from harborrag_core.testing.net_faults import SilentProxy, SilentServer

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

LOOKUPS = ("load_key", "caller_grants", "locate", "document_facts")
REFUSED_PORT = 1
TEST_GUARD_SECONDS = 3.0
"""Bounds each call in the test itself, so a reader without its own timeout fails fast."""
SETTLE_SECONDS = 5.0
"""How long teardown waits for lookups the reader abandoned, once their peer is closed."""
DRAIN_SECONDS = 1.0
"""How long an abandoned lookup may keep its pooled connection while the store stays silent."""
POLL_SECONDS = 0.02


@asynccontextmanager
async def _reader_on(
    port: int, timeout: timedelta, *, password: str = "unused"
) -> AsyncIterator[SqlPermissionReader]:
    """Yield a reader on ``127.0.0.1:port`` with ``timeout``; dispose of its engine after."""
    engine = create_access_engine(
        f"postgresql+asyncpg://acl:{password}@127.0.0.1:{port}/acl", lookup_timeout=timeout
    )
    try:
        yield SqlPermissionReader(engine, timeout=timeout)
    finally:
        await engine.dispose()


def _lookup(reader: SqlPermissionReader, method: str) -> Callable[[], Awaitable[object]]:
    """Return a call of ``method`` with arguments that would need the store."""
    calls: dict[str, Callable[[], Awaitable[object]]] = {
        "load_key": lambda: reader.load_key(ApiKeyId("0" * 24)),
        "caller_grants": lambda: reader.caller_grants(
            Caller(CallerKind.USER, UserId("usr_outage"), TenantId(CBTW))
        ),
        "locate": lambda: reader.locate(
            TenantId(CBTW), Narrowing(project_ids=frozenset({ProjectId("prj_outage")}))
        ),
        "document_facts": lambda: reader.document_facts([DocumentId("doc_outage")]),
    }
    return calls[method]


async def _timed_failure(
    call: Callable[[], Awaitable[object]],
) -> tuple[HarborAuthorizationUnavailableError, float]:
    """Run ``call``, expect the unavailable error, and return it with the seconds it took."""
    started = time.monotonic()
    with pytest.raises(HarborAuthorizationUnavailableError) as raised:
        async with asyncio.timeout(TEST_GUARD_SECONDS):
            await call()
    return raised.value, time.monotonic() - started


@pytest.mark.chaos
@pytest.mark.parametrize("method", LOOKUPS)
async def test_lookups_fail_fast_when_the_store_refuses(method: str) -> None:
    """Kills the mutant that catches ``SQLAlchemyError`` only: the refusal is a raw ``OSError``."""
    async with _reader_on(REFUSED_PORT, timedelta(seconds=0.5)) as reader:
        error, elapsed = await _timed_failure(_lookup(reader, method))

    assert elapsed < 1.5
    assert error.__cause__ is not None
    assert str(error) == "permission store unavailable"


@pytest.mark.chaos
@pytest.mark.parametrize("method", LOOKUPS)
async def test_lookups_time_out_when_the_store_hangs(method: str) -> None:
    """Kills the mutant without ``asyncio.timeout``: the silent server never answers."""
    async with SilentServer() as server, _reader_on(server.port, timedelta(seconds=0.2)) as reader:
        error, elapsed = await _timed_failure(_lookup(reader, method))

    assert elapsed < 1.0
    assert isinstance(error.__cause__, TimeoutError)


@pytest.mark.chaos
async def test_unavailable_error_names_no_dsn_or_password() -> None:
    """Kills the mutant whose message carries the engine URL rendered with its password."""
    password = secrets.token_urlsafe(16)
    async with _reader_on(REFUSED_PORT, timedelta(seconds=0.5), password=password) as reader:
        error, _ = await _timed_failure(_lookup(reader, "load_key"))

    text = "".join(traceback.format_exception(error))
    assert str(error) == "permission store unavailable"
    assert password not in text
    assert f"127.0.0.1:{REFUSED_PORT}/acl" not in text


def _proxy_to(url: sa.URL) -> SilentProxy:
    """Return a proxy to the PostgreSQL that ``url`` names, on whatever host it runs."""
    return SilentProxy(url.port or 5432, upstream_host=url.host or "127.0.0.1")


async def _settle_abandoned_lookups() -> None:
    """Wait for lookups the reader abandoned to finish, now that their peer is closed."""
    others = asyncio.all_tasks() - {asyncio.current_task()}
    if others:
        await asyncio.wait(others, timeout=SETTLE_SECONDS)


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
@pytest.mark.parametrize("method", LOOKUPS)
async def test_lookups_time_out_when_the_store_goes_silent_mid_query(
    method: str, acl_postgres_url: sa.URL
) -> None:
    """A warm pooled connection whose peer goes silent still fails within the timeout.

    Cancelling the query makes asyncpg wait, without a bound, for the server to close its
    cancel request; a silent peer never does. Kills the mutant that awaits the query
    directly under ``asyncio.timeout`` instead of through a shielded task.
    """
    engine: AsyncEngine | None = None
    try:
        async with _proxy_to(acl_postgres_url) as proxy:
            proxied = acl_postgres_url.set(host="127.0.0.1", port=proxy.port)
            engine = create_access_engine(
                proxied.render_as_string(hide_password=False), lookup_timeout=timedelta(seconds=5)
            )
            reader = SqlPermissionReader(engine, timeout=timedelta(seconds=0.3))
            await _lookup(reader, method)()
            proxy.go_silent()

            error, elapsed = await _timed_failure(_lookup(reader, method))
        await _settle_abandoned_lookups()
    finally:
        if engine is not None:
            await engine.dispose()

    assert elapsed < 1.0
    assert isinstance(error.__cause__, TimeoutError)


def _checked_out_connections(engine: AsyncEngine) -> int:
    """Return how many pooled connections are checked out of ``engine``."""
    pool = engine.pool
    assert isinstance(pool, sa.pool.QueuePool)
    return pool.checkedout()


async def _checked_out_after(engine: AsyncEngine, seconds: float) -> int:
    """Wait until no connection is checked out or ``seconds`` pass; return how many still are."""
    deadline = time.monotonic() + seconds
    while _checked_out_connections(engine) and time.monotonic() < deadline:
        await asyncio.sleep(POLL_SECONDS)
    return _checked_out_connections(engine)


async def _attempts_until_success(call: Callable[[], Awaitable[object]], *, limit: int) -> int:
    """Return the attempt on which ``call`` first succeeds, or ``limit + 1`` when none does."""
    for attempt in range(1, limit + 1):
        with contextlib.suppress(HarborAuthorizationUnavailableError):
            await call()
            return attempt
    return limit + 1


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_abandoned_lookup_frees_its_connection_while_the_store_stays_silent(
    acl_postgres_url: sa.URL,
) -> None:
    """An abandoned lookup gives its pooled connection back at once, not when the peer closes.

    The first cancel makes SQLAlchemy close the invalidated connection gracefully, which
    waits without a bound for asyncpg's cancel request to a silent peer. The second cancel
    makes it force-close the connection instead. Kills the mutants that drop either cancel:
    the slot stays held until the proxy closes, so a black-holed store would hold all ten.
    The force-closed connection fails the first lookup after recovery, as any stale pooled
    connection does, and the next lookup reconnects.
    """
    engine: AsyncEngine | None = None
    try:
        async with _proxy_to(acl_postgres_url) as proxy:
            proxied = acl_postgres_url.set(host="127.0.0.1", port=proxy.port)
            engine = create_access_engine(
                proxied.render_as_string(hide_password=False), lookup_timeout=timedelta(seconds=5)
            )
            reader = SqlPermissionReader(engine, timeout=timedelta(seconds=0.3))
            await _lookup(reader, "load_key")()
            proxy.go_silent()
            await _timed_failure(_lookup(reader, "load_key"))

            held = await _checked_out_after(engine, DRAIN_SECONDS)
            proxy.resume()
            attempts = await _attempts_until_success(_lookup(reader, "load_key"), limit=3)
        await _settle_abandoned_lookups()
    finally:
        if engine is not None:
            await engine.dispose()

    assert held == 0
    assert attempts <= 2


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_slow_lookup_on_a_healthy_store_leaves_the_next_lookup_working(
    acl_postgres_url: sa.URL,
) -> None:
    """A lookup that times out on a healthy store costs the next lookup nothing.

    A held table lock makes the lookup outlast its deadline. The healthy server answers
    the first cancel within the grace, so the connection closes cleanly and the next
    lookup succeeds on its first attempt. Kills the mutant that sends the second cancel
    at once, which cuts the clean close short and leaves a closed connection in the pool.
    """
    dsn = acl_postgres_url.render_as_string(hide_password=False)
    owner = create_control_plane_engine(dsn, poolclass=NullPool)
    engine = create_access_engine(dsn, lookup_timeout=timedelta(seconds=5))
    reader = SqlPermissionReader(engine, timeout=timedelta(seconds=0.3))
    try:
        await _lookup(reader, "load_key")()
        async with owner.begin() as holder:
            await holder.execute(sa.text("LOCK TABLE acl_api_keys IN ACCESS EXCLUSIVE MODE"))
            await _timed_failure(_lookup(reader, "load_key"))
        await _settle_abandoned_lookups()

        await _lookup(reader, "load_key")()
    finally:
        await engine.dispose()
        await owner.dispose()


class _LateFailureConnection:
    """A connection whose query never answers and fails with a reset on its second cancel."""

    async def execute(self, statement: object) -> object:
        """Outlast the first cancel, then fail as a dying driver can, instead of re-raising.

        Failing only after both cancels matters: ``Task.cancel`` on a task that has
        already ended also silences asyncio's report, so only a failure after the second
        cancel depends on the reader consuming it.
        """
        del statement
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise ConnectionResetError("the store reset the connection") from None
        return None


class _LateFailureEngine:
    """An engine whose every connection is a ``_LateFailureConnection``."""

    dialect = SimpleNamespace(name="sqlite")

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_LateFailureConnection]:
        """Yield a connection that fails late."""
        yield _LateFailureConnection()


def _unfinished_tasks() -> set[asyncio.Task[Any]]:
    """Return every task but the current one that has not ended."""
    return {task for task in asyncio.all_tasks() - {asyncio.current_task()} if not task.done()}


@pytest.mark.chaos
async def test_aclose_ends_abandoned_lookups_at_once() -> None:
    """Closing the reader leaves no abandoned lookup running, without waiting out the grace.

    The connection outlasts the first cancel, as asyncpg does on a silent peer, so only the
    cancel ``aclose`` sends ends the lookup before the grace runs out. Kills the mutant
    whose ``aclose`` does nothing: the lookup would still be running.
    """
    reader = SqlPermissionReader(
        cast(AsyncEngine, _LateFailureEngine()), timeout=timedelta(seconds=0.3)
    )
    with pytest.raises(HarborAuthorizationUnavailableError):
        await reader.load_key(ApiKeyId("0" * 24))
    abandoned = _unfinished_tasks()

    await reader.aclose()
    still_running = _unfinished_tasks()
    await reader.aclose()

    assert len(abandoned) == 1
    assert still_running == set()


@pytest.mark.chaos
async def test_late_failure_of_an_abandoned_lookup_is_consumed() -> None:
    """An abandoned lookup that fails after its deadline leaves no unretrieved error.

    Kills the mutant that drops ``fetch.exception()``: asyncio would then report the
    abandoned lookup's failure as never retrieved.
    """
    reports: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reports.append(context))
    try:
        reader = SqlPermissionReader(
            cast(AsyncEngine, _LateFailureEngine()), timeout=timedelta(seconds=0.05)
        )
        with pytest.raises(HarborAuthorizationUnavailableError):
            await reader.load_key(ApiKeyId("0" * 24))
        await _settle_abandoned_lookups()
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)

    assert [context.get("message") for context in reports] == []
