"""The upgrade stops while the access reader role can log in, and changes no role itself.

Roles are shared by the whole server, so each test puts back the ones it changed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    ACCESS_READER_ROLE,
    ACCESS_SEARCH_LOGIN,
)
from harborrag_adapters.repositories.database.control_plane.migrations import _build_config

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.xdist_group("acl_postgres"),
]

LoginUrl = Callable[[str], Awaitable[sa.URL]]
PREVIOUS_REVISION = "0057"
REVISION = "0058"
"""The revision under test; a later one may change tables the migrator does not own."""
_CAN_LOG_IN = "SELECT rolcanlogin FROM pg_catalog.pg_roles WHERE rolname = :role"
_STAMPED = "SELECT version_num FROM alembic_version"


@asynccontextmanager
async def _engine(url: sa.URL) -> AsyncIterator[AsyncEngine]:
    """Yield an engine without a pool on ``url``, disposed afterwards."""
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _execute(url: sa.URL, *statements: str) -> None:
    """Run the statements together in one transaction."""
    async with _engine(url) as engine, engine.begin() as connection:
        for statement in statements:
            await connection.execute(sa.text(statement))


async def _scalar(url: sa.URL, statement: str, **values: object) -> object:
    """Return the one value ``statement`` selects, or ``None`` without a row."""
    async with _engine(url) as engine, engine.connect() as connection:
        return await connection.scalar(sa.text(statement), values)


async def _migrate(url: sa.URL, step: Callable[..., None], revision: str) -> None:
    """Upgrade or downgrade the database to ``revision``, signed in as ``url`` says."""
    config = _build_config(url.render_as_string(hide_password=False))
    await asyncio.to_thread(step, config, revision)


@pytest_asyncio.fixture
async def migrator_url(acl_postgres_url: sa.URL, acl_login_url: LoginUrl) -> AsyncIterator[sa.URL]:
    """Yield a login on a database one revision back; take the reader role's login afterwards.

    It holds rights on Alembic's own table only, because the revision under test changes no
    role and no other table.
    """
    migrator = f"acl_migrator_{uuid4().hex[:12]}"
    await _migrate(acl_postgres_url, command.downgrade, PREVIOUS_REVISION)
    await _execute(
        acl_postgres_url,
        f"CREATE ROLE {migrator} NOLOGIN",
        f"GRANT SELECT, UPDATE ON alembic_version TO {migrator}",
    )
    try:
        yield await acl_login_url(migrator)
    finally:
        await _execute(
            acl_postgres_url,
            f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN",
            f"DROP OWNED BY {migrator}",
            f"DROP ROLE {migrator}",
        )


async def test_upgrade_passes_once_the_reader_role_cannot_log_in(
    acl_postgres_url: sa.URL, search_login_url: sa.URL, migrator_url: sa.URL
) -> None:
    """After the command the stop names, an upgrade, a downgrade and a second upgrade pass.

    The search login, which permission lookups sign in with, keeps its own login and still
    reads the grants. Kills the mutants: a stop that ignores whether the role can log in, a
    revision that needs a right on the role, and a downgrade that gives the login back.
    """
    await _execute(acl_postgres_url, f"ALTER ROLE {ACCESS_READER_ROLE} LOGIN")
    await _refused_upgrade(migrator_url)
    await _execute(acl_postgres_url, f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN")
    can_log_in: list[object] = []

    for step, revision in (
        (command.upgrade, REVISION),
        (command.downgrade, PREVIOUS_REVISION),
        (command.upgrade, REVISION),
    ):
        await _migrate(migrator_url, step, revision)
        can_log_in.append(await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_READER_ROLE))

    assert can_log_in == [False, False, False]
    assert await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_SEARCH_LOGIN) is True
    assert await _scalar(search_login_url, "SELECT count(*) FROM acl_grants") == 0


async def test_upgrade_passes_without_the_reader_role(
    acl_postgres_url: sa.URL, migrator_url: sa.URL
) -> None:
    """A database whose operator dropped the role upgrades, and the role is not created again.

    Kills the mutant that asks for a reader role that cannot log in, instead of refusing one
    that can.
    """
    moved = f"acl_moved_{uuid4().hex[:12]}"
    await _execute(acl_postgres_url, f"ALTER ROLE {ACCESS_READER_ROLE} RENAME TO {moved}")
    try:
        await _migrate(migrator_url, command.upgrade, REVISION)
        can_log_in = await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_READER_ROLE)
        stamped = await _scalar(acl_postgres_url, _STAMPED)
    finally:
        await _execute(acl_postgres_url, f"ALTER ROLE {moved} RENAME TO {ACCESS_READER_ROLE}")

    assert can_log_in is None
    assert stamped == REVISION


async def _refused_upgrade(url: sa.URL) -> str:
    """Return PostgreSQL's message and hint, without the statement, of an upgrade that stops."""
    with pytest.raises(sa.exc.DBAPIError) as refusal:
        await _migrate(url, command.upgrade, REVISION)
    return str(refusal.value.orig)


@pytest.mark.usefixtures("migrator_url")
@pytest.mark.parametrize("search_attribute", ["LOGIN", "NOLOGIN"])
async def test_upgrade_stops_while_the_reader_role_can_log_in(
    search_attribute: str, acl_postgres_url: sa.URL
) -> None:
    """The upgrade changes nothing and says what to run, whatever the search role may do.

    It runs as a superuser, who could take the login away. No session is open on the reader
    role, as when every service is stopped for the upgrade. With both logins, nothing then
    tells a login in use from a leftover one. Kills the mutants: a login taken away because
    the search role can log in or no session is open, and a stop that names neither the
    setting to check nor the command to run.
    """
    await _execute(
        acl_postgres_url,
        f"ALTER ROLE {ACCESS_SEARCH_LOGIN} {search_attribute}",
        f"ALTER ROLE {ACCESS_READER_ROLE} LOGIN",
    )

    message = await _refused_upgrade(acl_postgres_url)

    assert "HARBORRAG_ACCESS_DB_URL" in message
    assert ACCESS_SEARCH_LOGIN in message
    assert f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN" in message
    assert await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_READER_ROLE) is True
    assert await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_SEARCH_LOGIN) is (
        search_attribute == "LOGIN"
    )
    assert await _scalar(acl_postgres_url, _STAMPED) == PREVIOUS_REVISION
