"""The SQL reader fails fast and closed when the permission store is down.

The ``chaos`` tests need no database. The mid-query test needs PostgreSQL behind a proxy,
so it is ``integration``.
"""

from __future__ import annotations

import asyncio
import secrets
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
    create_access_engine,
)
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, ProjectId, TenantId, UserId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.canary_corpus import CBTW
from harborrag_core.security.grants import Caller, CallerKind

from .outage import SilentProxy, SilentServer

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

LOOKUPS = ("load_key", "caller_grants", "locate", "document_facts")
REFUSED_PORT = 1
TEST_GUARD_SECONDS = 3.0
"""Bounds each call in the test itself, so a reader without its own timeout fails fast."""
SETTLE_SECONDS = 5.0
"""How long teardown waits for lookups the reader abandoned, once their peer is closed."""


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
        async with SilentProxy(acl_postgres_url.port or 5432) as proxy:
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
