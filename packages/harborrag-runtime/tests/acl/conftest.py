"""Fixtures of the runtime ACL tests: the Qdrant they run on and the canary worlds.

``world`` gives a test a canary search world of its own. ``shared_world`` gives every test of
a module one world, loaded once, with its recorders emptied before each test; such a module
runs its tests in the module's event loop, with ``pytest.mark.asyncio(loop_scope="module")``.
A test that changes the world, such as one that revokes a grant or breaks the store, takes
``world``. ``live_world`` and ``shared_live_world`` do the same for the live canary world,
reset into a copy of a migrated database: SQLite with an embedded Qdrant (``local``), or the
disposable PostgreSQL and Qdrant (``live``). The disposable services and the migrated
templates come from the root ``conftest.py``.
"""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio

from harborrag_runtime.testing.acl_live_world import (
    CanaryEndpoints,
    LiveCanaryWorld,
    live_canary_world,
)
from harborrag_runtime.testing.acl_postgres import database_from_template, enable_search_login
from harborrag_runtime.testing.acl_world import CanarySearchWorld, canary_search_world

QDRANT_BACKENDS = [
    pytest.param(
        "embedded",
        marks=[
            pytest.mark.graybox,
            pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
        ],
    ),
    pytest.param("server", marks=pytest.mark.integration),
]
"""An embedded in-memory Qdrant, and the disposable Qdrant server."""
LIVE_WORLDS = [
    pytest.param(
        "local",
        marks=[
            pytest.mark.graybox,
            pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
        ],
    ),
    pytest.param("live", marks=[pytest.mark.integration, pytest.mark.xdist_group("acl_postgres")]),
]
"""A migrated SQLite copy with an embedded Qdrant, and the disposable PostgreSQL and Qdrant.

The live worlds share one xdist worker, because each search login URL stops working once
another world sets that server-wide login's password.
"""


def _qdrant_url(request: pytest.FixtureRequest) -> str | None:
    """Return ``None`` for the embedded parameter, else the disposable server's URL."""
    if request.param == "embedded":
        return None
    return str(request.getfixturevalue("acl_qdrant_url"))


@pytest.fixture(params=QDRANT_BACKENDS)
def qdrant_url(request: pytest.FixtureRequest) -> str | None:
    """Return the Qdrant a canary world opens on: ``None`` for embedded, else the server's URL."""
    return _qdrant_url(request)


@pytest_asyncio.fixture
async def world(qdrant_url: str | None) -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on the parametrized Qdrant, removed afterwards."""
    async with canary_search_world(qdrant_url=qdrant_url) as opened:
        yield opened


@pytest.fixture(scope="module", params=QDRANT_BACKENDS)
def shared_qdrant_url(request: pytest.FixtureRequest) -> str | None:
    """Return the Qdrant a module's shared world opens on, as ``qdrant_url`` does."""
    return _qdrant_url(request)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def module_world(shared_qdrant_url: str | None) -> AsyncIterator[CanarySearchWorld]:
    """Yield one canary search world for the whole module, removed after its last test."""
    async with canary_search_world(qdrant_url=shared_qdrant_url) as opened:
        yield opened


@pytest.fixture
def shared_world(module_world: CanarySearchWorld) -> CanarySearchWorld:
    """Return the module's world with no Qdrant call, drop or query embedding recorded yet."""
    module_world.reset_recorders()
    return module_world


def _sqlite_copy(template: Path, folder: Path) -> CanaryEndpoints:
    """Copy the migrated SQLite template into ``folder`` and return it as both logins."""
    path = folder / "control.db"
    shutil.copyfile(template, path)
    url = f"sqlite+aiosqlite:///{path}"
    return CanaryEndpoints(owner_url=url, search_url=url)


@pytest.fixture(params=LIVE_WORLDS)
def live_endpoints(request: pytest.FixtureRequest, tmp_path: Path) -> CanaryEndpoints:
    """Return a fresh migrated database and the Qdrant a live canary world opens on.

    A sync fixture, so it requests the PostgreSQL fixtures only for the ``live`` parameter.
    """
    if request.param == "local":
        return _sqlite_copy(request.getfixturevalue("acl_sqlite_template"), tmp_path)
    owner_url = request.getfixturevalue("acl_postgres_url")
    search_url = request.getfixturevalue("search_login_url")
    return CanaryEndpoints(
        owner_url=owner_url.render_as_string(hide_password=False),
        search_url=search_url.render_as_string(hide_password=False),
        qdrant_url=str(request.getfixturevalue("acl_qdrant_url")),
    )


@pytest_asyncio.fixture
async def live_world(live_endpoints: CanaryEndpoints) -> AsyncIterator[LiveCanaryWorld]:
    """Yield a live canary world of the test's own, after its first reset."""
    async with live_canary_world(live_endpoints) as opened:
        yield opened


@asynccontextmanager
async def _module_endpoints(
    request: pytest.FixtureRequest, folder: Path
) -> AsyncIterator[CanaryEndpoints]:
    """Yield a migrated database copy for a whole module, dropping a server copy after."""
    if request.param == "local":
        yield _sqlite_copy(request.getfixturevalue("acl_sqlite_template"), folder)
        return
    admin_url = request.getfixturevalue("acl_postgres_admin_url")
    template = request.getfixturevalue("acl_postgres_template")
    async with database_from_template(
        admin_url.render_as_string(hide_password=False), template
    ) as owner_url:
        yield CanaryEndpoints(
            owner_url=owner_url,
            search_url=await enable_search_login(owner_url),
            qdrant_url=str(request.getfixturevalue("acl_qdrant_url")),
        )


@pytest_asyncio.fixture(scope="module", loop_scope="module", params=LIVE_WORLDS)
async def module_live_world(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[LiveCanaryWorld]:
    """Yield one live canary world for the whole module; no test may change it."""
    async with AsyncExitStack() as stack:
        endpoints = await stack.enter_async_context(
            _module_endpoints(request, tmp_path_factory.mktemp("live_world"))
        )
        yield await stack.enter_async_context(live_canary_world(endpoints))


@pytest.fixture
def shared_live_world(module_live_world: LiveCanaryWorld) -> LiveCanaryWorld:
    """Return the module's live world with no drop, embedding or parse recorded yet."""
    module_live_world.reset_recorders()
    return module_live_world
