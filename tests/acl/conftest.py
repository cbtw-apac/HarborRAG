"""Fixtures of the root ACL tests, which serve one canary world over HTTP and over MCP.

The app's and the MCP server's test helpers live in test directories with no package, so
this module puts those directories on ``sys.path``, with the adapters' tests for the SQL
canary seeder. Import the bridged helpers in test modules or inside fixtures, never at the
top of this module. The ``server`` world reads every permission from PostgreSQL through the
search login, as production does. Every key is synthetic and is never printed.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    ACCESS_SEARCH_LOGIN,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_core.base import utc_now
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_runtime.testing.acl_world import (
    KEY_ENVIRONMENT,
    CanaryPermissions,
    CanarySearchWorld,
    canary_search_world,
)

if TYPE_CHECKING:
    from acl_support import ManualClock

    from harborrag_core.ports.access import PermissionReader

_REPOSITORY = Path(__file__).resolve().parents[2]
BRIDGED_TEST_DIRECTORIES = tuple(
    _REPOSITORY / "packages" / package / "tests"
    for package in ("harborrag-app", "harborrag-mcp-server", "harborrag-adapters")
)
"""The app's, the MCP server's and the adapters' test directories, which root tests import."""
for _directory in BRIDGED_TEST_DIRECTORIES:
    if str(_directory) not in sys.path:
        sys.path.insert(0, str(_directory))

ACL_POSTGRES_URL_ENV = "HARBORRAG_ACL_TEST_POSTGRES_URL"
"""Names a disposable PostgreSQL whose login may create databases and change roles."""
ACL_QDRANT_URL_ENV = "HARBORRAG_ACL_TEST_QDRANT_URL"
"""Names a disposable Qdrant whose collections the tests may create and delete."""
SHELL_VARIABLES = (
    "HARBORRAG_LOCAL_SOURCE_ROOT",
    "HARBORRAG_TENANT_ID",
    "HARBORRAG_INGESTION_TENANT_ID",
    "HARBORRAG_AUTH_MODE",
    "HARBORRAG_AUTH_SECRET",
    "HARBORRAG_MCP_KEY_STORE",
    "HARBORRAG_MCP_KEYS_PATH",
    "HARBORRAG_MCP_READER_TENANT_ID",
)
"""Variables a developer's shell may export that change how the app or MCP server starts."""
APP_ENVIRONMENT = {
    "HARBORRAG_HOST": "127.0.0.1",
    "HARBORRAG_ENV": KEY_ENVIRONMENT,
    "HARBORRAG_HTTP_RATE_DEFAULT": "100000",
    "HARBORRAG_HTTP_RATE_CHAT": "100000",
}
"""The app's environment: loopback, keys of the corpus's environment, no practical rate limit."""


@dataclass(frozen=True)
class PostgresTemplate:
    """A database migrated to head on the disposable PostgreSQL, which each world copies.

    Attributes:
        admin_url: The disposable server's URL, as a login that may create databases.
        name: The template database's name.
    """

    admin_url: sa.URL
    name: str


@dataclass(frozen=True)
class WorldBackend:
    """The services a ``server`` world runs on.

    Attributes:
        qdrant_url: The disposable Qdrant the corpus is loaded into.
        postgres: The template every world's permission database is copied from.
    """

    qdrant_url: str
    postgres: PostgresTemplate


def _live_url(variable: str) -> str:
    """Return the service URL ``variable`` names, skip without one, and fail under CI.

    Call it inside a fixture, so the strict ACL hook sees the skip.
    """
    value = os.environ.get(variable)
    if not value:
        if os.environ.get("CI"):
            pytest.fail(f"{variable} is required in CI")
        pytest.skip(f"{variable} is not set")
    return value


async def _run_outside_transaction(url: sa.URL, *statements: str) -> None:
    """Run ``statements`` in autocommit, as CREATE DATABASE, DROP DATABASE and ALTER ROLE need."""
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


async def _search_login_url(admin_url: sa.URL, database_url: sa.URL) -> sa.URL:
    """Let the search login in with a fresh random password and return its URL on the database.

    Roles belong to the whole server, so each world sets a new password. The URL hides it
    when printed.
    """
    password = secrets.token_urlsafe(16)
    await _run_outside_transaction(
        admin_url, f"ALTER ROLE \"{ACCESS_SEARCH_LOGIN}\" LOGIN PASSWORD '{password}'"
    )
    return database_url.set(username=ACCESS_SEARCH_LOGIN, password=password)


@asynccontextmanager
async def _postgres_permissions(template: PostgresTemplate) -> AsyncIterator[CanaryPermissions]:
    """Seed the corpus into a fresh copy of ``template`` and read it as the search login.

    Keys are issued now, because the MCP transport checks their expiry on the real clock.
    The database is dropped on exit.
    """
    from acl.sql_world import SqlCanaryWorld

    database = f"harborrag_parity_{uuid4().hex}"
    await _run_outside_transaction(
        template.admin_url, f'CREATE DATABASE "{database}" TEMPLATE "{template.name}"'
    )
    owner_url = template.admin_url.set(database=database)
    owner = create_control_plane_engine(
        owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        seeded = await SqlCanaryWorld.seed(
            owner, CANARY_CORPUS, environment=KEY_ENVIRONMENT, issued_at=utc_now()
        )
        search_url = await _search_login_url(template.admin_url, owner_url)
        seeded.open_reader(search_url.render_as_string(hide_password=False))
        try:
            yield CanaryPermissions(reader=seeded.reader, keys=seeded.raw_keys)
        finally:
            await seeded.close()
    finally:
        await owner.dispose()
        await _run_outside_transaction(template.admin_url, _drop_database(database))


@pytest.fixture(scope="session")
def parity_postgres() -> Iterator[PostgresTemplate]:
    """Yield a template database migrated to head, dropped after the session.

    Its name differs from the adapters' template, so the two sessions never drop each other's.
    """
    admin_url = sa.make_url(_live_url(ACL_POSTGRES_URL_ENV))
    name = f"harborrag_parity_template_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
    asyncio.run(
        _run_outside_transaction(admin_url, _drop_database(name), f'CREATE DATABASE "{name}"')
    )
    run_migrations(admin_url.set(database=name).render_as_string(hide_password=False))
    yield PostgresTemplate(admin_url=admin_url, name=name)
    asyncio.run(_run_outside_transaction(admin_url, _drop_database(name)))


@pytest.fixture(
    params=[
        pytest.param(
            "embedded",
            marks=[
                pytest.mark.graybox,
                pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
            ],
        ),
        pytest.param(
            "server",
            marks=[pytest.mark.integration, pytest.mark.xdist_group("acl_postgres")],
        ),
    ]
)
def world_backend(request: pytest.FixtureRequest) -> WorldBackend | None:
    """Return the services of a ``server`` world, or ``None`` for the embedded one.

    The embedded world runs on an in-memory Qdrant and the in-memory permission store.
    The ``server`` world shares the ``acl_postgres`` xdist group with the adapters' tests,
    because both set the search login's password.
    """
    if request.param == "embedded":
        return None
    return WorldBackend(
        qdrant_url=_live_url(ACL_QDRANT_URL_ENV),
        postgres=request.getfixturevalue("parity_postgres"),
    )


@pytest.fixture
def clock() -> ManualClock:
    """Return the clock of the world's key cache."""
    from acl_support import ManualClock

    return ManualClock()


@pytest_asyncio.fixture
async def world_permissions(
    world_backend: WorldBackend | None,
) -> AsyncIterator[CanaryPermissions | None]:
    """Yield the corpus in PostgreSQL for a ``server`` world, or ``None`` for the embedded one."""
    if world_backend is None:
        yield None
        return
    async with _postgres_permissions(world_backend.postgres) as permissions:
        yield permissions


@pytest_asyncio.fixture
async def world(
    world_backend: WorldBackend | None,
    world_permissions: CanaryPermissions | None,
    clock: ManualClock,
) -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on the parametrized services, removed afterwards."""
    async with canary_search_world(
        qdrant_url=None if world_backend is None else world_backend.qdrant_url,
        monotonic=clock.monotonic,
        permissions=world_permissions,
    ) as opened:
        yield opened


@pytest.fixture
def world_reader(
    world: CanarySearchWorld, world_permissions: CanaryPermissions | None
) -> PermissionReader:
    """Return the permission store the world's key, access and final checks read."""
    return world.store if world_permissions is None else world_permissions.reader


@pytest.fixture(autouse=True)
def _http_app_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Start every app a test builds on loopback, with dev keys and a database of its own.

    The admin routes get a service over a store of their own, which no test here reads.
    """
    from app_test_access import StubAccessAdminResources, access_fixture

    from harborrag_app.api import app as api_app

    for name in SHELL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in APP_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", f"sqlite+aiosqlite:///{tmp_path}/control.db")
    admin = access_fixture()
    monkeypatch.setattr(
        api_app,
        "select_access_admin_service",
        lambda *, forget_key: StubAccessAdminResources(admin.admin_service(forget_key)),
    )
