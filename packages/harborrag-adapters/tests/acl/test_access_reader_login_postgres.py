"""The access reader role loses a login it was given, unless that login may be in use.

Every upgrade here runs as a role that holds CREATEROLE and is no superuser. Roles are
shared by the whole server, so each test puts back the ones it changed.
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
PREVIOUS_REVISION = "0056"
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
    """Yield a CREATEROLE login on a database one revision back; restore the access roles.

    It may administer the reader role, which PostgreSQL 16 asks for besides CREATEROLE. It
    owns nothing: the revision under test touches no table but Alembic's own.
    """
    migrator = f"acl_migrator_{uuid4().hex[:12]}"
    await _migrate(acl_postgres_url, command.downgrade, PREVIOUS_REVISION)
    await _execute(
        acl_postgres_url,
        f"CREATE ROLE {migrator} NOLOGIN CREATEROLE",
        f"GRANT {ACCESS_READER_ROLE} TO {migrator} WITH ADMIN OPTION",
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


@pytest.mark.parametrize("attribute", ["LOGIN", "NOLOGIN"])
async def test_upgrade_leaves_the_reader_role_without_a_login(
    attribute: str, acl_postgres_url: sa.URL, search_login_url: sa.URL, migrator_url: sa.URL
) -> None:
    """The reader role cannot log in after an upgrade, a downgrade and a second upgrade.

    The search login, which permission lookups sign in with, keeps its own login and still
    reads the grants. Kills the mutants: a login given to a role created by hand left in
    place, NOLOGIN set on the search login as well, and a downgrade that gives the login back.
    """
    await _execute(acl_postgres_url, f"ALTER ROLE {ACCESS_READER_ROLE} {attribute}")
    can_log_in: list[object] = []

    for step, revision in (
        (command.upgrade, "head"),
        (command.downgrade, PREVIOUS_REVISION),
        (command.upgrade, "head"),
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

    Kills the mutant that alters the role without checking that it exists.
    """
    moved = f"acl_moved_{uuid4().hex[:12]}"
    await _execute(acl_postgres_url, f"ALTER ROLE {ACCESS_READER_ROLE} RENAME TO {moved}")
    try:
        await _migrate(migrator_url, command.upgrade, "head")
        can_log_in = await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_READER_ROLE)
        stamped = await _scalar(acl_postgres_url, _STAMPED)
    finally:
        await _execute(acl_postgres_url, f"ALTER ROLE {moved} RENAME TO {ACCESS_READER_ROLE}")

    assert can_log_in is None
    assert stamped != PREVIOUS_REVISION


async def _refused_upgrade(migrator_url: sa.URL) -> str:
    """Return PostgreSQL's message and hint, without the statement, of an upgrade that stops."""
    with pytest.raises(sa.exc.DBAPIError) as refusal:
        await _migrate(migrator_url, command.upgrade, "head")
    return str(refusal.value.orig)


async def test_upgrade_stops_while_only_the_reader_role_can_log_in(
    acl_postgres_url: sa.URL, migrator_url: sa.URL
) -> None:
    """A deployment that signs in as the reader role is told what to change, and keeps it.

    With no login on the search role, the reader role is the only one permission lookups
    could be using. Kills the mutant that takes the login without looking at the search role.
    """
    await _execute(
        acl_postgres_url,
        f"ALTER ROLE {ACCESS_SEARCH_LOGIN} NOLOGIN",
        f"ALTER ROLE {ACCESS_READER_ROLE} LOGIN",
    )

    message = await _refused_upgrade(migrator_url)

    assert f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN" in message
    assert "HARBORRAG_ACCESS_DB_URL" in message
    assert await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_READER_ROLE) is True
    assert await _scalar(acl_postgres_url, _STAMPED) == PREVIOUS_REVISION


@pytest.mark.usefixtures("search_login_url")
async def test_upgrade_stops_while_a_session_uses_the_reader_role(
    acl_postgres_url: sa.URL, acl_login_url: LoginUrl, migrator_url: sa.URL
) -> None:
    """A service signed in as the reader role keeps its login although the search login works.

    Once the session is gone, the same upgrade passes. Kills the mutant that does not look
    at the server's sessions: the service could not open its next connection.
    """
    reader_url = await acl_login_url(ACCESS_READER_ROLE)
    async with _engine(reader_url) as service, service.connect():
        message = await _refused_upgrade(migrator_url)
        kept = await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_READER_ROLE)

    await _migrate(migrator_url, command.upgrade, "head")

    assert f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN" in message
    assert kept is True
    assert await _scalar(acl_postgres_url, _CAN_LOG_IN, role=ACCESS_READER_ROLE) is False


@pytest.mark.usefixtures("search_login_url")
async def test_upgrade_that_may_not_change_the_role_names_the_command_to_run(
    acl_postgres_url: sa.URL, migrator_url: sa.URL
) -> None:
    """A migrating role without the right stops with the command for a superuser.

    Kills the mutant that lets PostgreSQL's bare "permission denied" end the upgrade.
    """
    await _execute(
        acl_postgres_url,
        f"ALTER ROLE {ACCESS_READER_ROLE} LOGIN",
        f"REVOKE {ACCESS_READER_ROLE} FROM {migrator_url.username}",
        f"ALTER ROLE {migrator_url.username} NOCREATEROLE",
    )

    message = await _refused_upgrade(migrator_url)

    assert "As a superuser" in message
    assert f"ALTER ROLE {ACCESS_READER_ROLE} NOLOGIN" in message
    assert await _scalar(acl_postgres_url, _STAMPED) == PREVIOUS_REVISION
