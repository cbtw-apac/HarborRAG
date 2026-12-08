from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_core.contracts.errors import HarborConfigurationError, HarborUnavailableError
from harborrag_core.ports.access import PermissionReader
from harborrag_engine.security.access_service import AccessService
from harborrag_runtime.composition import access as access_composition
from harborrag_runtime.composition.access import AccessResources, open_access_resources
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CONTROL_DSN = "postgresql+asyncpg://owner:control-secret@db.internal:5432/harborrag"
ACCESS_DSN = "postgresql+asyncpg://harborrag_search:access-secret@db.internal:5432/harborrag"
SQLITE_DSN = "sqlite+aiosqlite:///:memory:"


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


def _resources(engine: object, *, check: bool = True) -> AccessResources:
    return AccessResources(
        service=cast(AccessService, object()),
        reader=cast(PermissionReader, object()),
        engine=cast(AsyncEngine, engine),
        check_login_is_read_only=check,
    )


@pytest.fixture(autouse=True)
def _fresh_dev_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access_composition, "_logged_control_login_fallback", False)


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_open_access_outside_dev_requires_access_db_url(env: str) -> None:
    """Mutant killed: silent fallback to the owner login outside dev."""
    settings = RuntimeSettings(env=env, control_db_url=CONTROL_DSN, secrets_encryption_key="k" * 32)

    with pytest.raises(HarborConfigurationError) as raised:
        open_access_resources(settings)

    assert "HARBORRAG_ACCESS_DB_URL" in str(raised.value)
    assert "control-secret" not in str(raised.value)
    assert "db.internal" not in str(raised.value)


@pytest.mark.asyncio
async def test_open_access_in_dev_falls_back_to_control_db_and_skips_write_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mutants killed: dev refused without a URL, or the write check run in dev."""
    settings = RuntimeSettings(env="dev", control_db_url=SQLITE_DSN)

    with caplog.at_level(logging.INFO, logger="harborrag.runtime.composition"):
        resources = open_access_resources(settings)
    try:
        assert resources.check_login_is_read_only is False
        assert resources.engine.url.get_backend_name() == "sqlite"
        await resources.start()
    finally:
        await resources.aclose()
    assert "access.lookups_use_control_login" in caplog.text


def test_dev_fallback_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    """Mutant killed: the fallback event repeated on every build."""
    settings = RuntimeSettings(env="dev", control_db_url=SQLITE_DSN)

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
        secrets_encryption_key="k" * 32,
    )

    resources = open_access_resources(settings)

    assert resources.check_login_is_read_only is True


def test_sqlite_access_url_outside_dev_is_not_checked() -> None:
    """Mutant killed: write check applied to SQLite."""
    settings = RuntimeSettings(
        env="staging",
        control_db_url=CONTROL_DSN,
        access_db_url=SQLITE_DSN,
        secrets_encryption_key="k" * 32,
    )

    assert open_access_resources(settings).check_login_is_read_only is False


def test_postgres_access_url_in_dev_is_not_checked() -> None:
    """Mutant killed: write check applied in dev, which would stop the API on a laptop."""
    settings = RuntimeSettings(env="dev", control_db_url=SQLITE_DSN, access_db_url=ACCESS_DSN)

    assert open_access_resources(settings).check_login_is_read_only is False


@pytest.mark.asyncio
async def test_start_refuses_a_login_that_can_write_acl_tables() -> None:
    """Mutant killed: write check skipped."""
    resources = _resources(_Engine(("acl_grants",)))

    with pytest.raises(HarborConfigurationError, match="acl_grants"):
        await resources.start()


@pytest.mark.asyncio
async def test_start_accepts_a_read_only_login() -> None:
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
async def test_aclose_disposes_the_engine() -> None:
    engine = AsyncMock()

    await _resources(engine).aclose()

    engine.dispose.assert_awaited_once()
