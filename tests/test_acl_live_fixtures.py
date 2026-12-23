"""The root conftest's guard for the disposable services the live ACL tests run on."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_runtime.testing import acl_postgres
from harborrag_runtime.testing.acl_postgres import create_template_database, drop_database

pytestmark = pytest.mark.acl

ROOT = Path(__file__).resolve().parents[1]
POSTGRES_URL = "HARBORRAG_ACL_TEST_POSTGRES_URL"
SET_URL = "postgresql+asyncpg://acl:secret@127.0.0.1:5432/acl"
LONGEST_NAME = 63
"""Bytes PostgreSQL keeps of a database's name; it cuts the rest off."""


def _root_conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location("harborrag_root_conftest", ROOT / "conftest.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", None], ids=["empty", "unset"])
def test_require_live_url_fails_in_ci_when_unset(value: str | None) -> None:
    """Under CI a missing service URL fails the test and names the variable.

    A skip is caught too, so the mutant fails this test instead of skipping it.

    Mutant killed: a skip in CI, which turns a missing service into a silent pass.
    """
    environ = {"CI": "true"} if value is None else {"CI": "true", POSTGRES_URL: value}

    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as refused:
        _root_conftest().require_live_url(POSTGRES_URL, environ=environ)

    assert refused.type is pytest.fail.Exception
    assert POSTGRES_URL in str(refused.value)


@pytest.mark.unit
def test_require_live_url_skips_locally_when_unset() -> None:
    """Outside CI a missing service URL skips the test, so a laptop without one stays green."""
    with pytest.raises(pytest.skip.Exception, match=POSTGRES_URL):
        _root_conftest().require_live_url(POSTGRES_URL, environ={})


@pytest.mark.unit
def test_require_live_url_returns_the_set_value() -> None:
    """A set service URL is returned as it is, under CI or not."""
    conftest = _root_conftest()

    assert conftest.require_live_url(POSTGRES_URL, environ={POSTGRES_URL: SET_URL}) == SET_URL
    assert (
        conftest.require_live_url(POSTGRES_URL, environ={"CI": "true", POSTGRES_URL: SET_URL})
        == SET_URL
    )


@pytest.mark.unit
def test_run_on_own_loop_finishes_a_coroutine_from_inside_a_running_loop() -> None:
    """A coroutine runs to its end whether or not the caller's thread runs a loop.

    A module-scoped async fixture can be the first to request the PostgreSQL template,
    and the template is built from inside that fixture's running loop.

    Mutant killed: the coroutine run with ``asyncio.run`` on the caller's thread, which
    raises ``RuntimeError`` inside a running loop, so every live case of such a module
    errors when it runs alone.
    """
    conftest = _root_conftest()

    async def answer() -> int:
        await asyncio.sleep(0)
        return 42

    async def from_a_running_loop() -> int:
        return int(conftest.run_on_own_loop(answer()))

    assert asyncio.run(from_a_running_loop()) == 42
    assert conftest.run_on_own_loop(answer()) == 42


@pytest.mark.unit
def test_template_name_differs_between_processes_of_one_worker() -> None:
    """Two processes that run as the same worker name their templates apart, whole in 63 bytes.

    Mutants killed: a template named after the xdist worker alone, which a second process
    on the server drops while the first still copies it; and a name PostgreSQL cuts short,
    which loses the part that differs.
    """
    environ = {"PYTEST_XDIST_WORKER": "gw127"}
    first, second = (_root_conftest().template_database_name(environ) for _ in range(2))

    assert first != second
    assert max(len(name.encode()) for name in (first, second)) <= LONGEST_NAME


@pytest.mark.unit
def test_failed_template_is_dropped_and_its_own_error_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error that stopped the template is raised, with a note when the drop fails too.

    Mutants killed: a half-made template left on the server, and the drop's error raised in
    place of the first one.
    """
    dropped: list[str] = []

    async def create(_admin_url: str, _name: str) -> None:
        raise RuntimeError("migration failed")

    async def drop(_admin_url: str, name: str) -> None:
        dropped.append(name)
        raise ConnectionError("server gone")

    monkeypatch.setattr(acl_postgres, "create_template_database", create)
    monkeypatch.setattr(acl_postgres, "drop_database", drop)

    with pytest.raises(RuntimeError, match="migration failed") as raised:
        _root_conftest().make_template_database(SET_URL, "half_made")

    assert dropped == ["half_made"]
    assert "ConnectionError" in raised.value.__notes__[0]


async def _databases(admin_url: str) -> set[str]:
    """Return the name of every database on the server."""
    engine = create_async_engine(admin_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            return set(await connection.scalars(sa.text("SELECT datname FROM pg_database")))
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.xdist_group("acl_postgres")
async def test_session_template_stays_while_another_process_makes_and_drops_its_own(
    acl_postgres_admin_url: sa.URL, acl_postgres_template: str
) -> None:
    """The session's template and one named as another process would exist side by side.

    The other name is made with this process's environment, so it stands for a second
    pytest process on the same server: the same worker, with another random suffix. The names
    are compared first, so a failure never drops the template the session still needs.

    Mutants killed: a template named after the xdist worker alone, whether the fixture or
    ``template_database_name`` does it.
    """
    admin_url = acl_postgres_admin_url.render_as_string(hide_password=False)
    other = _root_conftest().template_database_name()
    assert other != acl_postgres_template
    assert other.rpartition("_")[0] == acl_postgres_template.rpartition("_")[0]

    try:
        await create_template_database(admin_url, other)
        during = await _databases(admin_url)
    finally:
        await drop_database(admin_url, other)
    after = await _databases(admin_url)

    assert {acl_postgres_template, other} <= during
    assert acl_postgres_template in after
    assert other not in after
