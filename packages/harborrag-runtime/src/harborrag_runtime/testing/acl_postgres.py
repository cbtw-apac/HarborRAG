"""Disposable PostgreSQL databases for the access-control tests: a template, copies, logins.

Test support only, and it ships in the wheel, so it never imports pytest; the root
``conftest.py`` wraps these helpers in fixtures. Every function takes the URL of a login
that may create databases and change roles on a disposable server. Each URL carries a
password, and so does each URL returned: never log or print one.

Typical usage example:

    template = await create_template_database(admin_url, "harborrag_acl_template_example")
    async with database_from_template(admin_url, template) as owner_url:
        search_url = await enable_search_login(owner_url)
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    ACCESS_SEARCH_LOGIN,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations

DATABASE_PREFIX = "harborrag_acl_"
"""Start of every database ``database_from_template`` creates; a random suffix follows."""
PASSWORD_BYTES = 16
"""Random bytes in each password ``enable_login`` sets."""
_STAGE_LOGIN = sa.text(
    "SELECT count(*) FROM (SELECT set_config('harborrag.login_role', :role, true), "
    "set_config('harborrag.login_password', :password, true)) AS staged"
)
"""Put the role and its new password in settings of the transaction, as bound parameters."""
_ALTER_STAGED_LOGIN = sa.text(
    "DO $$ BEGIN EXECUTE format('ALTER ROLE %I LOGIN PASSWORD %L', "
    "current_setting('harborrag.login_role'), current_setting('harborrag.login_password')); "
    "END $$"
)
"""Give the staged role LOGIN with the staged password; the statement text holds neither."""


async def create_template_database(admin_url: str, name: str) -> str:
    """Create database ``name`` migrated to head, replacing any database of that name.

    The migrations dispose of their engine, so no session stays on the template and
    ``CREATE DATABASE ... TEMPLATE`` can copy it straight away.

    Args:
        admin_url: The disposable server, as a login that may create databases.
        name: The template's name; any database of this name is dropped first.

    Returns:
        The template's name, for ``database_from_template``.
    """
    await _run_outside_transaction(admin_url, _drop_statement(name), f'CREATE DATABASE "{name}"')
    migrated = sa.make_url(admin_url).set(database=name)
    await asyncio.to_thread(run_migrations, migrated.render_as_string(hide_password=False))
    return name


async def drop_database(admin_url: str, name: str) -> None:
    """Drop database ``name`` if it exists, ending every session on it first.

    Args:
        admin_url: The disposable server, as a login that may drop databases.
        name: The database to drop.
    """
    await _run_outside_transaction(admin_url, _drop_statement(name))


@asynccontextmanager
async def database_from_template(admin_url: str, template: str) -> AsyncIterator[str]:
    """Copy ``template`` into a new database and drop the copy on exit.

    A copy per test replaces row cleanup, because the triggers refuse DELETE and TRUNCATE
    on the audit log. Each copy has a random name, so copies never clash.

    Args:
        admin_url: The disposable server, as a login that may create databases.
        template: The database to copy, with no session open on it.

    Yields:
        str: The copy's URL, as the same login, which owns the copy.
    """
    name = f"{DATABASE_PREFIX}{uuid4().hex}"
    await _run_outside_transaction(admin_url, f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    try:
        # Database grants from migration 0053 are not copied with the template.
        await _run_outside_transaction(
            admin_url, f'REVOKE TEMPORARY ON DATABASE "{name}" FROM PUBLIC'
        )
        yield sa.make_url(admin_url).set(database=name).render_as_string(hide_password=False)
    finally:
        await drop_database(admin_url, name)


async def enable_login(owner_url: str, role: str) -> str:
    """Give a migrated role LOGIN with a fresh random password and return its URL.

    Roles belong to the whole server, so every call sets a new password, and a URL an
    earlier call returned no longer opens a new session. The password travels only as a
    bound parameter of an engine that hides its parameters, so neither SQLAlchemy's
    statement log nor its errors show it; a failure is also raised without the driver's
    error.

    Args:
        owner_url: A database on the disposable server, as a login that may change roles.
        role: A role the migrations created, such as the search login.

    Returns:
        The URL of ``role`` on the same database.

    Raises:
        RuntimeError: The server refused the change; the message names the role and the
            driver's error class only.
    """
    password = secrets.token_urlsafe(PASSWORD_BYTES)
    engine = create_async_engine(owner_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            await connection.execute(_STAGE_LOGIN, {"role": role, "password": password})
            await connection.execute(_ALTER_STAGED_LOGIN)
    except sa.exc.DBAPIError as exc:
        raise RuntimeError(f"could not let {role} log in: {type(exc.orig).__name__}") from None
    finally:
        await engine.dispose()
    login = sa.make_url(owner_url).set(username=role, password=password)
    return login.render_as_string(hide_password=False)


async def enable_search_login(owner_url: str) -> str:
    """Let the search login in with a fresh random password and return its URL.

    Args:
        owner_url: A database on the disposable server, as a login that may change roles.

    Returns:
        The search login's URL on the same database.
    """
    return await enable_login(owner_url, ACCESS_SEARCH_LOGIN)


async def _run_outside_transaction(url: str, *statements: str) -> None:
    """Run ``statements`` in autocommit, as CREATE DATABASE, DROP DATABASE and ALTER ROLE need."""
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            for statement in statements:
                await connection.execute(sa.text(statement))
    finally:
        await engine.dispose()


def _drop_statement(name: str) -> str:
    """Return the statement that drops database ``name`` and ends its sessions."""
    return f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'
