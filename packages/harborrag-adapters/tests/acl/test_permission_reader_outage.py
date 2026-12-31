"""The SQL reader fails fast and closed when the permission store is down.

The ``chaos`` tests need no database. The mid-query, drain and cut tests need PostgreSQL
behind a proxy, so they are ``integration``.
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
    ACCESS_MAX_OVERFLOW,
    ACCESS_POOL_SIZE,
    SqlPermissionReader,
    create_access_engine,
)
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, ProjectId, TenantId, UserId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.canary_corpus import CANARY_CORPUS, CANARY_ISSUED_AT, TENANT_A
from harborrag_core.security.grants import Caller, CallerKind
from harborrag_core.testing.net_faults import CuttableTcpProxy, SilentProxy, SilentServer

from .sql_world import SqlCanaryWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

LOOKUPS = ("load_key", "caller_grants", "locate", "document_facts")
FRONT_DOOR_LOOKUPS = ("load_key", "caller_grants", "locate")
"""The lookups that decide whether a request may run, before any search."""
REFUSED_PORT = 1
TEST_GUARD_SECONDS = 3.0
"""Bounds each call in the test itself, so a reader without its own timeout fails fast."""
SETTLE_SECONDS = 5.0
"""How long teardown waits for lookups the reader abandoned, once their peer is closed."""
DRAIN_SECONDS = 1.0
"""How long an abandoned lookup may keep its pooled connection while the store stays silent."""
POLL_SECONDS = 0.02
CUT_TIMEOUT = timedelta(seconds=1)
"""The reader's lookup timeout in the cut test; a cut must fail within it plus a margin."""
CUT_MARGIN_SECONDS = 0.5
CUT_KEY = "hr.user"
"""A seeded corpus key, so a recovered lookup must load a real record."""


@pytest.fixture(autouse=True)
def _collected_garbage() -> None:
    """Run the full collection now: late in a long run it pauses longer than a lookup may take."""
    gc.collect()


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
            Caller(CallerKind.USER, UserId("usr_outage"), TenantId(TENANT_A))
        ),
        "locate": lambda: reader.locate(
            TenantId(TENANT_A), Narrowing(project_ids=frozenset({ProjectId("prj_outage")}))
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
    the slot stays held until the proxy closes, so a black-holed store would hold the whole pool.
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


async def _seeded_key(owner_url: sa.URL) -> ApiKeyId:
    """Seed the canary corpus through the owner's login and return one real key's ID."""
    owner = create_control_plane_engine(
        owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        world = await SqlCanaryWorld.seed(
            owner, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
        )
    finally:
        await owner.dispose()
    return world.key_id(CUT_KEY)


async def _attempts_until_loaded(
    reader: SqlPermissionReader, key_id: ApiKeyId, *, limit: int
) -> int:
    """Return the attempt on which ``key_id`` first loads, or ``limit + 1`` when none does.

    An unavailable lookup and a lookup that answers "no key" both count as failed.
    """
    for attempt in range(1, limit + 1):
        with contextlib.suppress(HarborAuthorizationUnavailableError):
            if await reader.load_key(key_id) is not None:
                return attempt
    return limit + 1


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_mid_session_cut_fails_unavailable_then_recovers_after_restore(
    acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """A store cut mid-session fails the next lookup as unavailable, and a restore heals it.

    The search login reads a seeded key through a proxy that resets every open connection
    and refuses new ones. The pooled connection is dead after the cut, so the first lookup
    after the restore may fail once before the next reconnects and loads the key again.

    Mutants killed: a reset on the pooled connection read as "no key" or let out as a raw
    driver error, where only a refused connect or a timeout is translated; a reader that
    stays unavailable after the store comes back; a reader that answers "no key" without
    asking the store after a failure.
    """
    assert search_login_url.host is not None
    seeded = await _seeded_key(acl_postgres_url)
    engine: AsyncEngine | None = None
    try:
        async with CuttableTcpProxy(search_login_url.host, search_login_url.port or 5432) as proxy:
            engine = create_access_engine(
                proxy.url_for(search_login_url.render_as_string(hide_password=False)),
                lookup_timeout=CUT_TIMEOUT,
            )
            reader = SqlPermissionReader(engine, timeout=CUT_TIMEOUT)
            before = await reader.load_key(seeded)
            await proxy.cut()

            error, elapsed = await _timed_failure(lambda: reader.load_key(seeded))
            await proxy.restore()
            attempts = await _attempts_until_loaded(reader, seeded, limit=3)
        await _settle_abandoned_lookups()
    finally:
        if engine is not None:
            await engine.dispose()

    assert before is not None
    assert seeded == before.key_id
    assert str(error) == "permission store unavailable"
    assert elapsed < CUT_TIMEOUT.total_seconds() + CUT_MARGIN_SECONDS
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


class _SlowStoreEngine:
    """An engine with the access pool's size, whose queries wait while the store is slow.

    Attributes:
        dialect: The dialect the reader builds its statements for.
        answering: Set once the store answers again; a query that already waits then ends.
        slow: Whether a query sent now waits for ``answering``.
        held: Connections checked out now.
    """

    dialect = SimpleNamespace(name="sqlite")

    def __init__(self) -> None:
        self.answering = asyncio.Event()
        self.slow = True
        self.held = 0
        self._pool = asyncio.Semaphore(ACCESS_POOL_SIZE + ACCESS_MAX_OVERFLOW)

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_SlowStoreEngine]:
        """Yield this engine as the connection, once the pool has one free."""
        async with self._pool:
            self.held += 1
            try:
                yield self
            finally:
                self.held -= 1

    async def execute(self, statement: object) -> SimpleNamespace:
        """Answer with no rows, after the wait while the store is slow."""
        del statement
        if self.slow:
            await self.answering.wait()
        return SimpleNamespace(all=list)


@pytest.mark.chaos
@pytest.mark.parametrize("method", FRONT_DOOR_LOOKUPS)
async def test_searches_on_a_slow_store_leave_connections_for_access_checks(method: str) -> None:
    """A key and a request are still checked while more searches than the pool holds wait.

    The searches then all get their answer, so each gives its connection back. Mutants
    killed: searches that may take every pooled connection, and an access check that waits
    for a place among them, both of which make the check wait out its deadline and fail as
    unavailable; and a search that keeps its place after its answer, which stops the ones
    behind it.
    """
    engine = _SlowStoreEngine()
    reader = SqlPermissionReader(cast(AsyncEngine, engine), timeout=timedelta(seconds=1))
    searches = [
        asyncio.create_task(reader.document_facts([DocumentId(f"doc_{number}")]))
        for number in range(2 * (ACCESS_POOL_SIZE + ACCESS_MAX_OVERFLOW))
    ]
    await asyncio.sleep(POLL_SECONDS)
    held_by_searches = engine.held

    engine.slow = False
    await _lookup(reader, method)()
    engine.answering.set()
    answers = await asyncio.gather(*searches)

    assert held_by_searches > 1
    assert answers == [{}] * len(searches)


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
