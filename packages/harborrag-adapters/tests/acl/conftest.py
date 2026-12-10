"""Database fixtures for the SQL-backed access-control tests."""

from __future__ import annotations

import asyncio
import os
import secrets
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    ACCESS_SEARCH_LOGIN,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations

ACL_POSTGRES_URL_ENV = "HARBORRAG_ACL_TEST_POSTGRES_URL"
"""Names a disposable PostgreSQL whose login may create databases and change roles."""

LoginUrl = Callable[[str], Awaitable[sa.URL]]
"""Give a role LOGIN and a fresh password, and return its URL on the test database."""

SQLITE_SCHEMA = pytest.param("sqlite", marks=pytest.mark.unit)
POSTGRES_SCHEMA = pytest.param(
    "postgres", marks=[pytest.mark.integration, pytest.mark.xdist_group("acl_postgres")]
)
SCHEMA_BACKENDS = [SQLITE_SCHEMA, POSTGRES_SCHEMA]
"""SQLite and PostgreSQL for a schema test whose SQLite run is ``unit``."""


def _enforce_foreign_keys(dbapi_connection: sqlite3.Connection, connection_record: object) -> None:
    """Turn on foreign keys, which SQLite leaves off for every new connection."""
    del connection_record
    dbapi_connection.execute("PRAGMA foreign_keys=ON")


@pytest.fixture
def migrated_sqlite(tmp_path: Path) -> Iterator[sa.Engine]:
    """Yield a sync engine on a SQLite file migrated to head, with foreign keys on."""
    path = tmp_path / "control.db"
    run_migrations(f"sqlite+aiosqlite:///{path}")
    engine = sa.create_engine(f"sqlite:///{path}")
    sa.event.listen(engine, "connect", _enforce_foreign_keys)
    try:
        yield engine
    finally:
        engine.dispose()


async def _run_outside_transaction(url: sa.URL, *statements: str) -> None:
    """Run ``statements`` in autocommit, as CREATE DATABASE and DROP DATABASE need."""
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            for statement in statements:
                await connection.execute(sa.text(statement))
    finally:
        await engine.dispose()


def _drop_database(name: str) -> str:
    """Return the statement that drops database ``name`` and ends its sessions."""
    return f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'


@pytest.fixture(scope="session")
def acl_postgres_admin_url() -> sa.URL:
    """Return the disposable PostgreSQL named by the environment, or skip without one.

    The skip sits in a fixture so the strict ACL hook sees it. Under CI a missing
    variable fails the test instead.
    """
    value = os.environ.get(ACL_POSTGRES_URL_ENV)
    if not value:
        if os.environ.get("CI"):
            pytest.fail(f"{ACL_POSTGRES_URL_ENV} is required in CI")
        pytest.skip(f"{ACL_POSTGRES_URL_ENV} is not set")
    return sa.make_url(value)


@pytest.fixture(scope="session")
def acl_postgres_template(acl_postgres_admin_url: sa.URL) -> Iterator[str]:
    """Yield the name of a database migrated to head, which each test copies.

    Migrations dispose of their engine, so no session stays on the template and
    ``CREATE DATABASE ... TEMPLATE`` can copy it.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    name = f"harborrag_acl_template_{worker}"
    asyncio.run(
        _run_outside_transaction(
            acl_postgres_admin_url, _drop_database(name), f'CREATE DATABASE "{name}"'
        )
    )
    run_migrations(acl_postgres_admin_url.set(database=name).render_as_string(hide_password=False))
    yield name
    asyncio.run(_run_outside_transaction(acl_postgres_admin_url, _drop_database(name)))


@pytest_asyncio.fixture
async def acl_postgres_url(
    acl_postgres_admin_url: sa.URL, acl_postgres_template: str
) -> AsyncIterator[sa.URL]:
    """Yield the owner's URL on a fresh copy of the template, dropped after the test.

    A copy per test replaces row cleanup, because the triggers refuse DELETE and
    TRUNCATE on the audit log. A copy does not keep the template's database grants, so
    the revoke of PUBLIC's TEMPORARY that migration 0053 made is applied again.
    """
    name = f"harborrag_acl_{uuid4().hex}"
    await _run_outside_transaction(
        acl_postgres_admin_url,
        f'CREATE DATABASE "{name}" TEMPLATE "{acl_postgres_template}"',
        f'REVOKE TEMPORARY ON DATABASE "{name}" FROM PUBLIC',
    )
    try:
        yield acl_postgres_admin_url.set(database=name)
    finally:
        await _run_outside_transaction(acl_postgres_admin_url, _drop_database(name))


@pytest_asyncio.fixture
async def empty_database_url(acl_postgres_admin_url: sa.URL) -> AsyncIterator[sa.URL]:
    """Yield the URL of a new empty database, dropped after the test."""
    name = f"harborrag_acl_{uuid4().hex}"
    await _run_outside_transaction(acl_postgres_admin_url, f'CREATE DATABASE "{name}"')
    try:
        yield acl_postgres_admin_url.set(database=name)
    finally:
        await _run_outside_transaction(acl_postgres_admin_url, _drop_database(name))


@pytest.fixture
def acl_login_url(acl_postgres_admin_url: sa.URL, acl_postgres_url: sa.URL) -> LoginUrl:
    """Return a function that lets a migrated role log in to the test database.

    Roles are shared by the whole server, so each call sets a new random password.
    The password is never logged; the URL hides it when printed.
    """

    async def login_url(role: str) -> sa.URL:
        password = secrets.token_urlsafe(16)
        await _run_outside_transaction(
            acl_postgres_admin_url, f"ALTER ROLE \"{role}\" LOGIN PASSWORD '{password}'"
        )
        return acl_postgres_url.set(username=role, password=password)

    return login_url


@pytest_asyncio.fixture
async def search_login_url(acl_login_url: LoginUrl) -> sa.URL:
    """Return the ``harborrag_search`` login's URL on the test database."""
    return await acl_login_url(ACCESS_SEARCH_LOGIN)
