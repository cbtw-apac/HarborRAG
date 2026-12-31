"""Wiring of the access service: which login, which checks, and which settings it refuses."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import traceback
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, call

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories import SqlPermissionReader
from harborrag_adapters.repositories.database.control_plane.engine import (
    ACCESS_MAX_OVERFLOW,
    ACCESS_POOL_SIZE,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    DOCUMENT_CHECK_CONNECTIONS,
)
from harborrag_core.contracts.errors import HarborConfigurationError, HarborUnavailableError
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_engine.security.access_admin_service import AccessAdminService
from harborrag_engine.security.access_service import UNVERIFIED_KEY_READS, AccessService
from harborrag_runtime.application.composition.selection import (
    select_access_admin_service,
    select_access_resources,
)
from harborrag_runtime.composition import access as access_composition
from harborrag_runtime.composition.access import (
    AccessAdminResources,
    AccessResources,
    open_access_resources,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.observability.access_telemetry import shared_access_telemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CONTROL_DSN = "postgresql+asyncpg://owner:control-secret@db.internal:5432/harborrag"
ACCESS_DSN = "postgresql+asyncpg://harborrag_search:access-secret@db.internal:5432/harborrag"
MEMORY_DSN = "sqlite+aiosqlite:///:memory:"
MEMORY_URI_DSN = "sqlite+aiosqlite:///file::memory:?uri=true"
MEMORY_MODE_DSN = "sqlite+aiosqlite:///file:canary?mode=memory&cache=shared&uri=true"
ENCRYPTION_KEY = "k" * 32


@pytest.fixture
def sqlite_dsn(tmp_path: Path) -> str:
    """A file-backed SQLite control database of this test's own."""
    return f"sqlite+aiosqlite:///{tmp_path}/control.db"


class _Connection:
    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names

    async def scalars(self, statement: object) -> Iterator[str]:
        return iter(self.names)


class _Engine:
    dialect = SimpleNamespace(name="postgresql")

    def __init__(self, names: tuple[str, ...]) -> None:
        self.connection = _Connection(names)

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_Connection]:
        yield self.connection


class _UnreachableEngine:
    dialect = SimpleNamespace(name="postgresql")

    def connect(self) -> None:
        raise OSError("connection refused")


class _SilentConnection:
    """A connection whose peer never answers, and whose cancel never completes either."""

    async def scalars(self, statement: object) -> Iterator[str]:
        """Outlast the first cancel, as asyncpg does while it waits on a silent peer."""
        del statement
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        await asyncio.Event().wait()
        return iter(())


class _SilentEngine:
    dialect = SimpleNamespace(name="postgresql")

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_SilentConnection]:
        yield _SilentConnection()


def _resources(
    engine: object, *, check: bool = True, reader: object | None = None
) -> AccessResources:
    return AccessResources(
        service=cast(AccessService, object()),
        reader=cast(SqlPermissionReader, reader),
        engine=cast(AsyncEngine, engine),
        check_login_is_read_only=check,
    )


@pytest.fixture(autouse=True)
def _fresh_dev_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access_composition, "_logged_control_login_fallback", False)


@pytest.fixture(autouse=True)
def _no_ambient_access_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decide each case from its arguments, never from an exported access URL."""
    monkeypatch.delenv("HARBORRAG_ACCESS_DB_URL", raising=False)


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_open_access_outside_dev_requires_access_db_url(env: str) -> None:
    """Mutant killed: silent fallback to the owner login outside dev."""
    settings = RuntimeSettings(
        env=env, control_db_url=CONTROL_DSN, secrets_encryption_key=ENCRYPTION_KEY
    )

    with pytest.raises(HarborConfigurationError) as raised:
        open_access_resources(settings)

    assert "HARBORRAG_ACCESS_DB_URL" in str(raised.value)
    assert "control-secret" not in str(raised.value)
    assert "db.internal" not in str(raised.value)


@pytest.mark.asyncio
async def test_open_access_in_dev_falls_back_to_control_db_and_skips_write_check(
    caplog: pytest.LogCaptureFixture, sqlite_dsn: str
) -> None:
    """Mutants killed: dev refused without a URL, or the write check run in dev."""
    settings = RuntimeSettings(env="dev", control_db_url=sqlite_dsn)

    with caplog.at_level(logging.INFO, logger="harborrag.runtime.composition"):
        resources = open_access_resources(settings)
    try:
        assert resources.check_login_is_read_only is False
        assert resources.engine.url.get_backend_name() == "sqlite"
        await resources.start()
    finally:
        await resources.aclose()
    assert "access.lookups_use_control_login" in caplog.text


def test_dev_fallback_is_logged_once(caplog: pytest.LogCaptureFixture, sqlite_dsn: str) -> None:
    """Mutant killed: the fallback event repeated on every build."""
    settings = RuntimeSettings(env="dev", control_db_url=sqlite_dsn)

    with caplog.at_level(logging.INFO, logger="harborrag.runtime.composition"):
        open_access_resources(settings)
        open_access_resources(settings)

    assert caplog.text.count("access.lookups_use_control_login") == 1


def test_postgres_access_url_outside_dev_checks_the_login() -> None:
    """Mutant killed: write check not scheduled for an explicit PostgreSQL URL outside dev."""
    settings = RuntimeSettings(
        env="prod",
        control_db_url=CONTROL_DSN,
        access_db_url=ACCESS_DSN,
        secrets_encryption_key=ENCRYPTION_KEY,
    )

    resources = open_access_resources(settings)

    assert resources.check_login_is_read_only is True


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_sqlite_access_url_outside_dev_is_refused(env: str, sqlite_dsn: str) -> None:
    """A SQLite access store is refused outside dev (PR 3 review M3).

    Mutant killed: a SQLite access store accepted outside dev, where it is not the control
    database and holds stale or no grants.
    """
    settings = RuntimeSettings(
        env=env,
        control_db_url=CONTROL_DSN,
        access_db_url=sqlite_dsn,
        secrets_encryption_key=ENCRYPTION_KEY,
    )

    with pytest.raises(HarborConfigurationError) as raised:
        open_access_resources(settings)

    assert "HARBORRAG_ACCESS_DB_URL" in str(raised.value)
    assert sqlite_dsn not in str(raised.value)


def test_sqlite_access_url_in_dev_is_not_checked(sqlite_dsn: str) -> None:
    """Mutant killed: the SQLite refusal applied in dev, which would stop a laptop's API."""
    settings = RuntimeSettings(env="dev", control_db_url=sqlite_dsn, access_db_url=sqlite_dsn)

    assert open_access_resources(settings).check_login_is_read_only is False


@pytest.mark.parametrize(
    ("variable", "overrides"),
    [
        pytest.param("HARBORRAG_ACCESS_DB_URL", {"access_db_url": MEMORY_DSN}, id="access_url"),
        pytest.param("HARBORRAG_CONTROL_DB_URL", {"control_db_url": MEMORY_DSN}, id="dev_fallback"),
        pytest.param(
            "HARBORRAG_ACCESS_DB_URL", {"access_db_url": MEMORY_URI_DSN}, id="uri_memory_file"
        ),
        pytest.param(
            "HARBORRAG_CONTROL_DB_URL", {"control_db_url": MEMORY_MODE_DSN}, id="uri_memory_mode"
        ),
    ],
)
def test_in_memory_sqlite_cannot_hold_the_access_store(
    variable: str, overrides: dict[str, str], sqlite_dsn: str
) -> None:
    """An in-memory SQLite database cannot hold the access store (PR 3 review M4).

    Mutant killed: an in-memory access store, a separate empty database on which every
    lookup is unavailable.
    """
    settings = RuntimeSettings(**{"env": "dev", "control_db_url": sqlite_dsn, **overrides})

    with pytest.raises(HarborConfigurationError, match=variable):
        open_access_resources(settings)


@pytest.mark.parametrize(
    "dsn",
    [
        pytest.param("not a url: search:url-secret@db.internal", id="unparsable"),
        pytest.param("postgresql+asyncpg://search:url-secret@db.internal:port/x", id="bad_port"),
        pytest.param("nosuchdb://search:url-secret@db.internal:5432/harborrag", id="no_dialect"),
        pytest.param("postgresql://search:url-secret@db.internal:5432/harborrag", id="no_driver"),
    ],
)
def test_malformed_access_url_names_the_variable_never_the_url(dsn: str) -> None:
    """An access URL no engine can be built from is refused by the setting's name.

    Mutant killed: SQLAlchemy's ``ArgumentError``, the port's ``ValueError`` or a missing
    driver's ``ModuleNotFoundError`` escaping, which names no setting.
    """
    settings = RuntimeSettings(
        env="prod",
        control_db_url=CONTROL_DSN,
        access_db_url=dsn,
        secrets_encryption_key=ENCRYPTION_KEY,
    )

    with pytest.raises(HarborConfigurationError) as raised:
        open_access_resources(settings)

    text = "".join(traceback.format_exception(raised.value))
    assert "HARBORRAG_ACCESS_DB_URL" in str(raised.value)
    assert "url-secret" not in text
    assert "db.internal" not in text


def test_an_access_url_with_an_installed_sync_driver_names_the_variable(tmp_path: Path) -> None:
    """A driver that is installed but not async is refused by the setting's name.

    Mutant killed: only a missing driver handled, so SQLAlchemy's ``InvalidRequestError``
    escapes where the sync driver of the URL is installed.
    """
    dsn = f"sqlite:///{tmp_path}/access.db"
    settings = RuntimeSettings(env="dev", control_db_url=MEMORY_DSN, access_db_url=dsn)

    with pytest.raises(HarborConfigurationError) as raised:
        open_access_resources(settings)

    text = "".join(traceback.format_exception(raised.value))
    assert "HARBORRAG_ACCESS_DB_URL names no installed async database driver" in str(raised.value)
    assert "InvalidRequestError" not in text


def test_postgres_access_url_in_dev_is_not_checked(sqlite_dsn: str) -> None:
    """Mutant killed: write check applied in dev, which would stop the API on a laptop."""
    settings = RuntimeSettings(env="dev", control_db_url=sqlite_dsn, access_db_url=ACCESS_DSN)

    assert open_access_resources(settings).check_login_is_read_only is False


def test_unverified_keys_can_hold_only_part_of_the_access_pool() -> None:
    """Kills a share of reads for unverified keys that could take every pooled connection.

    Counted twice, because a read abandoned at its deadline keeps its connection while the
    next one already runs.
    """
    assert 2 * UNVERIFIED_KEY_READS < ACCESS_POOL_SIZE + ACCESS_MAX_OVERFLOW


def test_searches_and_unverified_keys_together_leave_a_connection_for_a_known_key() -> None:
    """Kills a share for searches that, with the one for unverified keys, takes the whole pool.

    The reads for unverified keys count twice, as above.
    """
    held = DOCUMENT_CHECK_CONNECTIONS + 2 * UNVERIFIED_KEY_READS

    assert held < ACCESS_POOL_SIZE + ACCESS_MAX_OVERFLOW


def test_select_access_resources_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch, sqlite_dsn: str
) -> None:
    """Mutant killed: the API's selection building the service from defaults, not the env."""
    monkeypatch.setenv("HARBORRAG_ENV", "dev")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", sqlite_dsn)

    resources = select_access_resources()

    assert isinstance(resources.service, AccessService)
    assert resources.engine.url.render_as_string(hide_password=False) == sqlite_dsn


def test_the_access_service_reports_to_the_shared_access_telemetry(
    monkeypatch: pytest.MonkeyPatch, sqlite_dsn: str
) -> None:
    """The access service the API guard, retrieval and the reader share times its lookups.

    Mutant killed: the access service built without telemetry, so no context lookup is
    timed and no caller reaches the request span.
    """
    built = Mock(wraps=AccessService)
    monkeypatch.setattr(access_composition, "AccessService", built)

    open_access_resources(RuntimeSettings(env="dev", control_db_url=sqlite_dsn))

    assert built.call_args.kwargs["telemetry"] is shared_access_telemetry()


@pytest.mark.asyncio
async def test_select_access_admin_service_uses_the_owner_login_and_the_given_forget_key(
    monkeypatch: pytest.MonkeyPatch, sqlite_dsn: str, tmp_path: Path
) -> None:
    """The API's admin service writes through the control login and drops keys from its cache.

    Mutants killed: the admin service built on the read-only access login, which cannot
    write, and the ``forget_key`` lost on the way, which keeps a revoked key cached.
    """
    monkeypatch.setenv("HARBORRAG_ENV", "dev")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", sqlite_dsn)
    monkeypatch.setenv("HARBORRAG_ACCESS_DB_URL", f"sqlite+aiosqlite:///{tmp_path}/access.db")
    received: list[Callable[[ApiKeyId], None]] = []
    build = access_composition.open_access_admin

    def recording_build(
        settings: RuntimeSettings, *, forget_key: Callable[[ApiKeyId], None]
    ) -> AccessAdminResources:
        received.append(forget_key)
        return build(settings, forget_key=forget_key)

    monkeypatch.setattr(access_composition, "open_access_admin", recording_build)
    forgotten: list[ApiKeyId] = []

    resources = select_access_admin_service(forget_key=forgotten.append)
    try:
        assert isinstance(resources.service, AccessAdminService)
        assert resources.engine.url.render_as_string(hide_password=False) == sqlite_dsn
        assert received == [forgotten.append]
    finally:
        await resources.aclose()


@pytest.mark.asyncio
async def test_start_refuses_a_login_that_can_write_acl_tables() -> None:
    """Mutant killed: write check skipped."""
    resources = _resources(_Engine(("acl_grants",)))

    with pytest.raises(HarborConfigurationError, match="acl_grants"):
        await resources.start()


@pytest.mark.asyncio
async def test_start_accepts_a_read_only_login() -> None:
    """Mutant killed: a check that refuses every login, even one with no access table."""
    await _resources(_Engine(())).start()


@pytest.mark.asyncio
async def test_start_does_not_check_when_the_flag_is_off() -> None:
    """Mutant killed: the flag ignored, so dev and SQLite resources are checked."""
    await _resources(_UnreachableEngine(), check=False).start()


@pytest.mark.asyncio
async def test_start_reports_unreachable_store_as_unavailable() -> None:
    """Mutant killed: an unreachable store treated as a read-only login."""
    with pytest.raises(HarborUnavailableError):
        await _resources(_UnreachableEngine()).start()


@pytest.mark.asyncio
async def test_start_reports_a_silent_store_as_unavailable_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store that stops answering fails the start at the deadline, cancel included.

    Mutants killed: the grants read awaited without a deadline, and the deadline awaiting
    the cancelled read, which a silent peer never lets finish.
    """
    monkeypatch.setattr(access_composition, "LOGIN_CHECK_TIMEOUT", timedelta(seconds=0.05))
    started = time.monotonic()
    try:
        with pytest.raises(HarborUnavailableError):
            async with asyncio.timeout(2.0):
                await _resources(_SilentEngine()).start()
        elapsed = time.monotonic() - started
    finally:
        for stuck in asyncio.all_tasks() - {asyncio.current_task()}:
            stuck.cancel()

    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_aclose_closes_the_reader_before_disposing_the_engine() -> None:
    """Mutants killed: the reader left open, and the engine disposed of first.

    Disposing of the engine does not close a connection an abandoned lookup still holds.
    """
    steps = Mock()
    steps.reader.aclose = AsyncMock()
    steps.engine.dispose = AsyncMock()

    await _resources(steps.engine, reader=steps.reader).aclose()

    assert steps.mock_calls == [call.reader.aclose(), call.engine.dispose()]
