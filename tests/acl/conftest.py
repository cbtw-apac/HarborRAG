"""Fixtures of the root ACL tests, which serve one canary world over HTTP and over MCP.

The app's and the MCP server's test helpers live in test directories with no package, so
this module puts those two directories on ``sys.path``. Import the bridged helpers in test
modules or inside fixtures, never at the top of this module. The ``server`` world reads every
permission from PostgreSQL through the search login, as production does, on a copy of the
root ``conftest.py``'s template database. ``world`` gives a test a world of its own;
``shared_world`` gives every test of a module one world, for modules whose tests change
neither the world nor its clock. Every key is synthetic and is never printed.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_core.base import utc_now
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_runtime.testing.acl_postgres import database_from_template, enable_search_login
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
    for package in ("harborrag-app", "harborrag-mcp-server")
)
"""The app's and the MCP server's test directories, which root tests import."""
for _directory in BRIDGED_TEST_DIRECTORIES:
    if str(_directory) not in sys.path:
        sys.path.insert(0, str(_directory))

SQL_SEEDER_PATH = _REPOSITORY / "packages/harborrag-adapters/tests/acl/sql_world.py"
"""The adapters' SQL canary seeder, loaded by path so their tests stay off ``sys.path``."""
_SQL_SEEDER_MODULE = "harborrag_root_acl_sql_world"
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
WORLD_BACKENDS = [
    pytest.param(
        "embedded",
        marks=[
            pytest.mark.graybox,
            pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
        ],
    ),
    pytest.param(
        "server", marks=[pytest.mark.integration, pytest.mark.xdist_group("acl_postgres")]
    ),
]
"""An embedded Qdrant with the in-memory permission store, and the disposable servers.

The ``server`` world shares the ``acl_postgres`` xdist group with the other PostgreSQL tests,
because they all set the search login's password.
"""


@dataclass(frozen=True)
class WorldBackend:
    """The services a ``server`` world runs on.

    Attributes:
        qdrant_url: The disposable Qdrant the corpus is loaded into.
        postgres_admin_url: The disposable PostgreSQL, as a login that may create databases.
        postgres_template: The migrated template each world's permission database copies.
    """

    qdrant_url: str
    postgres_admin_url: sa.URL
    postgres_template: str


@dataclass(frozen=True)
class OpenedWorld:
    """A canary search world and the permission store it reads.

    Attributes:
        world: The world.
        reader: The store its key, access and final checks read: PostgreSQL through the
            search login in the ``server`` world, else the world's in-memory store.
    """

    world: CanarySearchWorld
    reader: PermissionReader


def _sql_seeder() -> ModuleType:
    """Return the adapters' SQL canary seeder, loaded from its file once per session."""
    if (loaded := sys.modules.get(_SQL_SEEDER_MODULE)) is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(_SQL_SEEDER_MODULE, SQL_SEEDER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_SQL_SEEDER_MODULE] = module
    spec.loader.exec_module(module)
    return module


@asynccontextmanager
async def _postgres_permissions(backend: WorldBackend) -> AsyncIterator[CanaryPermissions]:
    """Seed the corpus into a fresh copy of the template and read it as the search login.

    Keys are issued now, because the MCP transport checks their expiry on the real clock.
    The copy is dropped on exit.
    """
    admin_url = backend.postgres_admin_url.render_as_string(hide_password=False)
    async with database_from_template(admin_url, backend.postgres_template) as owner_url:
        owner = create_control_plane_engine(owner_url, poolclass=NullPool)
        try:
            seeded = await _sql_seeder().SqlCanaryWorld.seed(
                owner, CANARY_CORPUS, environment=KEY_ENVIRONMENT, issued_at=utc_now()
            )
            seeded.open_reader(await enable_search_login(owner_url))
            try:
                yield CanaryPermissions(reader=seeded.reader, keys=seeded.raw_keys)
            finally:
                await seeded.close()
        finally:
            await owner.dispose()


@asynccontextmanager
async def _opened_world(
    backend: WorldBackend | None, clock: ManualClock
) -> AsyncIterator[OpenedWorld]:
    """Open the canary search world on ``backend``, or embedded for ``None``, with ``clock``."""
    if backend is None:
        async with canary_search_world(monotonic=clock.monotonic) as embedded:
            yield OpenedWorld(embedded, embedded.store)
        return
    async with (
        _postgres_permissions(backend) as permissions,
        canary_search_world(
            qdrant_url=backend.qdrant_url, monotonic=clock.monotonic, permissions=permissions
        ) as served,
    ):
        yield OpenedWorld(served, permissions.reader)


def _world_backend(request: pytest.FixtureRequest) -> WorldBackend | None:
    """Return the services of a ``server`` parameter, or ``None`` for the embedded one.

    Called from a sync fixture, so the session's PostgreSQL template is built outside any
    event loop, and only for the ``server`` parameter.
    """
    if request.param == "embedded":
        return None
    return WorldBackend(
        qdrant_url=request.getfixturevalue("acl_qdrant_url"),
        postgres_admin_url=request.getfixturevalue("acl_postgres_admin_url"),
        postgres_template=request.getfixturevalue("acl_postgres_template"),
    )


def _clock() -> ManualClock:
    """Return a clock for a world's key cache, made now."""
    from acl_support import ManualClock

    return ManualClock()


@pytest.fixture(params=WORLD_BACKENDS)
def world_backend(request: pytest.FixtureRequest) -> WorldBackend | None:
    """Return the services of a test's own ``server`` world, or ``None`` for embedded."""
    return _world_backend(request)


@pytest.fixture
def clock() -> ManualClock:
    """Return the clock of the test's own world's key cache."""
    return _clock()


@pytest_asyncio.fixture
async def opened_world(
    world_backend: WorldBackend | None, clock: ManualClock
) -> AsyncIterator[OpenedWorld]:
    """Yield a world of the test's own on the parametrized services, removed afterwards."""
    async with _opened_world(world_backend, clock) as opened:
        yield opened


@pytest.fixture
def world(opened_world: OpenedWorld) -> CanarySearchWorld:
    """Return the test's own world, which the test may change."""
    return opened_world.world


@pytest.fixture
def world_reader(opened_world: OpenedWorld) -> PermissionReader:
    """Return the permission store the test's own world reads."""
    return opened_world.reader


@pytest.fixture(scope="module", params=WORLD_BACKENDS)
def shared_world_backend(request: pytest.FixtureRequest) -> WorldBackend | None:
    """Return the services of a module's shared ``server`` world, or ``None`` for embedded."""
    return _world_backend(request)


@pytest.fixture(scope="module")
def shared_clock() -> ManualClock:
    """Return the clock of the module's shared world's key cache; no test may advance it."""
    return _clock()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def shared_opened_world(
    shared_world_backend: WorldBackend | None, shared_clock: ManualClock
) -> AsyncIterator[OpenedWorld]:
    """Yield one world for the whole module, removed after its last test.

    The module's tests run in the module's event loop, with
    ``pytest.mark.asyncio(loop_scope="module")``, because the world's clients belong to it.
    """
    async with _opened_world(shared_world_backend, shared_clock) as opened:
        yield opened


@pytest.fixture
def shared_world(shared_opened_world: OpenedWorld) -> CanarySearchWorld:
    """Return the module's world with no Qdrant call, drop or query embedding recorded yet."""
    shared_opened_world.world.reset_recorders()
    return shared_opened_world.world


@pytest.fixture
def shared_world_reader(shared_opened_world: OpenedWorld) -> PermissionReader:
    """Return the permission store the module's shared world reads."""
    return shared_opened_world.reader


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
