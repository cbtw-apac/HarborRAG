"""Fixtures of the root ACL tests, which serve one canary world over HTTP and over MCP.

The app's and the MCP server's test helpers live in test directories with no package, so
this module puts those directories on ``sys.path``. Import the bridged helpers in test
modules or inside fixtures, never at the top of this module. ``surfaces`` gives a test a
world of its own and ``shared_surfaces`` gives every test of a module one world; ``world``
and ``shared_world`` give the same world's in-process parts. Each runs on the embedded
world (``embedded``) and on the live world over the disposable PostgreSQL and Qdrant
(``live``). A test that takes ``surfaces`` or ``shared_surfaces`` and no in-process part
also runs on a running stack (``stack``), but only when both ``HARBORRAG_E2E_API_URL`` and
``HARBORRAG_E2E_MCP_URL`` are set. Every key is synthetic and is never printed.
"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from harborrag_runtime.testing.acl_world import KEY_ENVIRONMENT

if TYPE_CHECKING:
    from acl_support import ManualClock

    from .parity_support import Surfaces
    from .parity_worlds import InProcessWorld, LiveServices, StackConfig

_REPOSITORY = Path(__file__).resolve().parents[2]
BRIDGED_TEST_DIRECTORIES = tuple(
    _REPOSITORY / "packages" / directory
    for directory in (
        "harborrag-app/tests",
        "harborrag-app/tests/acl_e2e",
        "harborrag-mcp-server/tests",
    )
)
"""The app's and the MCP server's test directories, which root tests import."""
for _directory in BRIDGED_TEST_DIRECTORIES:
    if str(_directory) not in sys.path:
        sys.path.insert(0, str(_directory))

SHELL_VARIABLES = (
    "HARBORRAG_LOCAL_SOURCE_ROOT",
    "HARBORRAG_TENANT_ID",
    "HARBORRAG_INGESTION_TENANT_ID",
    "HARBORRAG_AUTH_MODE",
    "HARBORRAG_AUTH_SECRET",
    "HARBORRAG_MCP_KEY_STORE",
    "HARBORRAG_MCP_KEYS_PATH",
    "HARBORRAG_MCP_READER_TENANT_ID",
    "HARBORRAG_CORPUS_ACCESS_MODE",
    "HARBORRAG_CORPUS_SHARED_TENANT_ID",
)
"""Variables a developer's shell may export that change how the app or MCP server starts."""
APP_ENVIRONMENT = {
    "HARBORRAG_HOST": "127.0.0.1",
    "HARBORRAG_ENV": KEY_ENVIRONMENT,
    "HARBORRAG_HTTP_RATE_DEFAULT": "100000",
    "HARBORRAG_HTTP_RATE_CHAT": "100000",
    "HARBORRAG_API_REQUESTS_PER_MINUTE": "10000",
    "HARBORRAG_API_REQUESTS_PER_MINUTE_PER_USER": "10000",
    "HARBORRAG_API_REQUESTS_PER_MINUTE_PER_TENANT": "10000",
}
"""The app's environment: loopback, keys of the corpus's environment, and rate limits no test
reaches, per second and per minute alike. A stack keeps its own limits, so its requests are
paced."""
API_URL_VARIABLE = "HARBORRAG_E2E_API_URL"
MCP_URL_VARIABLE = "HARBORRAG_E2E_MCP_URL"
KEYS_FILE_VARIABLE = "HARBORRAG_E2E_KEYS_FILE"
DEFAULT_KEYS_FILE = Path(".harborrag/acl-canary/keys.json")
"""Where ``harborrag acl canary-reset --yes`` writes its keys, under the checkout root."""
STACK = "stack"
IN_PROCESS_KINDS = [
    pytest.param(
        "embedded",
        marks=[
            pytest.mark.graybox,
            pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
        ],
    ),
    pytest.param("live", marks=[pytest.mark.integration, pytest.mark.xdist_group("acl_postgres")]),
]
"""The embedded world on the in-memory store, and the live world on the disposable services.

The live worlds share the ``acl_postgres`` xdist group with the other PostgreSQL tests,
because they all set the search login's password.
"""
STACK_KIND = pytest.param(STACK, marks=[pytest.mark.e2e, pytest.mark.xdist_group("acl_postgres")])
"""The running stack, which only a developer's ``make acl-e2e`` run selects.

Its tests take turns with each other and with the app's HTTP suites, which share the
``acl_postgres`` xdist group and may run on the same stack: both remove a grant that the
others need, and would find less than the corpus expects.
"""
_KINDS = {
    "world_kind": ("world", "surfaces"),
    "shared_world_kind": ("shared_world", "shared_surfaces"),
}
"""Each kind fixture, with the in-process fixture and the surfaces fixture that read it."""


def _stack_is_set(environ: Mapping[str, str] = os.environ) -> bool:
    """Tell whether both stack URLs are set."""
    return bool(environ.get(API_URL_VARIABLE)) and bool(environ.get(MCP_URL_VARIABLE))


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Parametrize every test of a world over its kinds, in one place.

    A test that needs an in-process part runs on ``embedded`` and ``live``. A test that
    needs only the surfaces also runs on ``stack`` when both stack URLs are set, so the
    parameter never appears, or skips, in the ``acl-gates`` job.
    """
    for fixture, (in_process, surfaces) in _KINDS.items():
        if fixture not in metafunc.fixturenames:
            continue
        kinds = list(IN_PROCESS_KINDS)
        if surfaces in metafunc.fixturenames and in_process not in metafunc.fixturenames:
            kinds += [STACK_KIND] if _stack_is_set() else []
        scope = "module" if fixture.startswith("shared_") else "function"
        metafunc.parametrize(fixture, kinds, indirect=True, scope=scope)


def _world_kind(request: pytest.FixtureRequest) -> str:
    """Return the kind of world the parameter names."""
    return str(request.param)


def _services(request: pytest.FixtureRequest, kind: str) -> LiveServices | StackConfig | None:
    """Return the services a world of ``kind`` runs on, or ``None`` for the embedded world.

    Called from a sync fixture, so the session's PostgreSQL template is built outside any
    event loop, and only for the ``live`` kind.
    """
    from .parity_worlds import LiveServices, read_stack_config

    if kind == STACK:
        keys_file = Path(os.environ.get(KEYS_FILE_VARIABLE) or DEFAULT_KEYS_FILE)
        return read_stack_config(
            os.environ[API_URL_VARIABLE],
            os.environ[MCP_URL_VARIABLE],
            keys_file if keys_file.is_absolute() else _REPOSITORY / keys_file,
        )
    if kind != "live":
        return None
    admin_url = request.getfixturevalue("acl_postgres_admin_url")
    return LiveServices(
        qdrant_url=request.getfixturevalue("acl_qdrant_url"),
        postgres_admin_url=admin_url.render_as_string(hide_password=False),
        postgres_template=request.getfixturevalue("acl_postgres_template"),
    )


def _clock() -> ManualClock:
    """Return a clock for a world's access cache, made now."""
    from acl_support import ManualClock

    return ManualClock()


@asynccontextmanager
async def _opened(
    services: LiveServices | StackConfig | None, clock: ManualClock
) -> AsyncIterator[Surfaces]:
    """Open the world ``services`` name, embedded for ``None``, with ``clock``."""
    from .parity_worlds import (
        InProcessSurfaces,
        LiveServices,
        StackSurfaces,
        embedded_world,
        live_world,
    )

    if services is None:
        async with embedded_world(clock) as embedded:
            yield InProcessSurfaces(embedded)
    elif isinstance(services, LiveServices):
        async with live_world(services, clock) as live:
            yield InProcessSurfaces(live)
    else:
        yield StackSurfaces(services)


@pytest.fixture
def world_kind(request: pytest.FixtureRequest) -> str:
    """Return the kind of the test's own world."""
    return _world_kind(request)


@pytest.fixture
def world_services(
    request: pytest.FixtureRequest, world_kind: str
) -> LiveServices | StackConfig | None:
    """Return the services the test's own world runs on."""
    return _services(request, world_kind)


@pytest.fixture
def clock() -> ManualClock:
    """Return the clock of the test's own world's access cache."""
    return _clock()


@pytest_asyncio.fixture
async def surfaces(
    world_services: LiveServices | StackConfig | None, clock: ManualClock
) -> AsyncIterator[Surfaces]:
    """Yield both transports of a world of the test's own, removed afterwards."""
    async with _opened(world_services, clock) as opened:
        yield opened


@pytest.fixture
def world(surfaces: Surfaces) -> InProcessWorld:
    """Return the in-process parts of the test's own world, which the test may change."""
    from .parity_worlds import in_process

    return in_process(surfaces)


@pytest.fixture(scope="module")
def shared_world_kind(request: pytest.FixtureRequest) -> str:
    """Return the kind of the module's shared world."""
    return _world_kind(request)


@pytest.fixture(scope="module")
def shared_world_services(
    request: pytest.FixtureRequest, shared_world_kind: str
) -> LiveServices | StackConfig | None:
    """Return the services the module's shared world runs on."""
    return _services(request, shared_world_kind)


@pytest.fixture(scope="module")
def shared_clock() -> ManualClock:
    """Return the clock of the module's shared world's access cache, which no test advances."""
    return _clock()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def shared_surfaces(
    shared_world_services: LiveServices | StackConfig | None, shared_clock: ManualClock
) -> AsyncIterator[Surfaces]:
    """Yield both transports of one world for the whole module, removed after its last test.

    The module's tests run in the module's event loop, with
    ``pytest.mark.asyncio(loop_scope="module")``, because the world's clients belong to it.
    No test may change the world or advance its clock.
    """
    async with _opened(shared_world_services, shared_clock) as opened:
        yield opened


@pytest.fixture
def shared_world(shared_surfaces: Surfaces) -> InProcessWorld:
    """Return the in-process parts of the module's world with no retrieval read recorded."""
    from .parity_worlds import in_process

    opened = in_process(shared_surfaces)
    opened.reset_recorders()
    return opened


@pytest.fixture(autouse=True)
def _http_app_environment(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Start every app a test builds on loopback, with dev keys and a database of its own.

    The admin routes get a service over a store of their own, which no test here reads,
    until a test serves a world with its admin. A stack test builds no app, so it keeps
    the shell's environment.
    """
    from app_test_access import StubAccessAdminResources, access_fixture

    from harborrag_app.api import app as api_app

    callspec = getattr(request.node, "callspec", None)
    if callspec is not None and STACK in {callspec.params.get(fixture) for fixture in _KINDS}:
        return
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
