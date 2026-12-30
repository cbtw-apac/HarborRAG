"""Repository-wide pytest setup, loaded before every package's own conftest.

It also serves the disposable services the live ACL tests of every package share, and a
SQLite database migrated once per session for the SQL tests to copy. A live fixture skips
without its service, or fails under CI, inside the fixture, so the strict ACL hook sees the
skip. A strict run of the whole ``acl`` group must also hold a test of every required layer
and run on one process. Heavy imports stay inside the fixtures, and no fixture prints a URL, since
each one carries a password.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from collections.abc import AsyncIterator, Coroutine, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

if TYPE_CHECKING:
    import sqlalchemy as sa

ACL_STRICT_ENV = "HARBORRAG_ACL_STRICT"
"""Set to ``1`` in the ``acl-gates`` job so a skipped ACL test fails the run."""
LIVE_URL_VARIABLES = (
    "HARBORRAG_ACL_TEST_POSTGRES_URL",
    "HARBORRAG_ACL_TEST_QDRANT_URL",
    "HARBORRAG_ACL_TEST_FALKORDB_URL",
)
"""The disposable PostgreSQL, Qdrant and FalkorDB the live ACL tests may change at will.

The PostgreSQL login may create databases and change roles.
"""
ACL_REQUIRED_LAYERS = ("unit", "contract", "integration", "graybox", "chaos", "e2e")
"""The layers a strict run of the whole ``acl`` group must select at least one test of."""
ACL_LAYERS_ENV = "HARBORRAG_ACL_REQUIRED_LAYERS"
"""Names, comma-separated, the layers a strict run requires; unset, it requires all of them.

A strict run of one folder, such as ``make acl-e2e``, names the layers that folder holds.
"""

_ACL_MARKER = "acl"
_STRICT_ON = "1"
_XDIST_REFUSAL = f"run the acl group under {ACL_STRICT_ENV}=1 with -n 0"
_MISSING_LAYERS = "the acl group selected no test of these layers: "
_BAD_LAYERS = (
    f"{ACL_LAYERS_ENV} must be a comma-separated list of {', '.join(ACL_REQUIRED_LAYERS)}; it is "
)
_POSTGRES_URL, _QDRANT_URL, _FALKORDB_URL = LIVE_URL_VARIABLES
_TEMPLATE_PREFIX = "harborrag_acl_template_"
_STRICT_KEY = pytest.StashKey[bool]()
"""Whether ``ACL_STRICT_ENV`` was on when the session was configured."""


def _import_langchain_without_transformers() -> None:
    """Import ``langchain_core`` while ``transformers`` is hidden from it.

    ``langchain_core.language_models.base`` tries ``from transformers import
    GPT2TokenizerFast`` at import time, only to count tokens when a model does
    not, and ``transformers`` imports ``torch`` on the way in. With the Docling
    extras installed that put about 550 MB into every pytest worker that touches
    a LangChain model, which no test uses. Hiding the module makes the import
    raise ImportError, which LangChain records once and handles; the block is
    lifted straight after, so Docling and anything else can still import
    ``transformers`` normally. An install without LangChain has nothing to
    pre-import.
    """
    if "transformers" in sys.modules:
        return
    sys.modules["transformers"] = None  # type: ignore[assignment]  # None blocks the import
    try:
        import langchain_core.language_models.base  # noqa: F401
    except ImportError:
        pass
    finally:
        if sys.modules.get("transformers", ...) is None:
            del sys.modules["transformers"]


_import_langchain_without_transformers()


def fail_skipped_acl_test(item: pytest.Item, report: pytest.TestReport, *, strict: bool) -> None:
    """Turn a skipped ``acl`` report into a failure when ``strict`` is set.

    Applies to the setup and call phases. An xfail stays as it is, because it is
    declared in code and reviewed. Module-level skips never reach this hook, so
    ACL fixtures skip inside fixtures.

    Args:
        item: The test the report belongs to.
        report: The report to change in place.
        strict: Whether ``HARBORRAG_ACL_STRICT=1`` is in force.
    """
    if not strict or report.outcome != "skipped" or hasattr(report, "wasxfail"):
        return
    if report.when not in {"setup", "call"} or item.get_closest_marker(_ACL_MARKER) is None:
        return
    reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
    report.outcome = "failed"
    report.longrepr = (
        f"acl test skipped under {ACL_STRICT_ENV}=1: {reason.removeprefix('Skipped: ')}"
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Apply ``fail_skipped_acl_test`` to each report when strict mode is on."""
    report = yield
    fail_skipped_acl_test(item, report, strict=item.config.stash.get(_STRICT_KEY, False))
    return report


def _strict_acl_group(config: pytest.Config) -> bool:
    """Tell whether this run is the whole ``acl`` group, ``-m acl`` exactly, in strict mode."""
    return (
        os.environ.get(ACL_STRICT_ENV) == _STRICT_ON and config.getoption("markexpr") == _ACL_MARKER
    )


def required_acl_layers(environ: Mapping[str, str] = os.environ) -> tuple[str, ...]:
    """Return the layers that ``HARBORRAG_ACL_REQUIRED_LAYERS`` names.

    Unset, it names every layer. The result follows the order of ``ACL_REQUIRED_LAYERS``,
    and spaces around a name are allowed.

    Args:
        environ: Where to read the setting.

    Returns:
        The layers a strict run of the whole ``acl`` group must select a test of.

    Raises:
        pytest.UsageError: The setting is empty, holds an empty name or names an unknown layer.
    """
    value = environ.get(ACL_LAYERS_ENV)
    if value is None:
        return ACL_REQUIRED_LAYERS
    names = {name.strip() for name in value.split(",")}
    if not names <= set(ACL_REQUIRED_LAYERS):
        raise pytest.UsageError(_BAD_LAYERS + repr(value))
    return tuple(layer for layer in ACL_REQUIRED_LAYERS if layer in names)


def missing_acl_layers(
    items: Sequence[pytest.Item], *, required: Sequence[str] = ACL_REQUIRED_LAYERS
) -> tuple[str, ...]:
    """Return the ``required`` layers that no item carries, in their order.

    Args:
        items: The tests the run selected.
        required: The layers the run must hold.

    Returns:
        The layers without a selected test; empty when every layer has one.
    """
    return tuple(
        layer
        for layer in required
        if not any(item.get_closest_marker(layer) is not None for item in items)
    )


def pytest_configure(config: pytest.Config) -> None:
    """Read strict mode once, and refuse a strict ``acl`` group run the checks cannot cover.

    ``HARBORRAG_ACL_STRICT`` is read here, before a fixture can clear it. The layer check
    needs every selected test in one process, and the PostgreSQL fixtures create server-wide
    roles that parallel workers would race on. The layer setting is checked here, so a bad
    value stops the run before the long collection.

    Args:
        config: The run's configuration, read for ``-m`` and ``-n``.

    Raises:
        pytest.UsageError: The strict ``acl`` group was started with ``-n`` other than 0,
            or ``HARBORRAG_ACL_REQUIRED_LAYERS`` is malformed.
    """
    config.stash[_STRICT_KEY] = os.environ.get(ACL_STRICT_ENV) == _STRICT_ON
    if not _strict_acl_group(config):
        return
    if config.getoption("numprocesses", None):
        raise pytest.UsageError(_XDIST_REFUSAL)
    required_acl_layers()


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    """Fail a strict ``acl`` group run that selected no test of a required layer.

    It applies only to ``-m acl`` exactly with ``HARBORRAG_ACL_STRICT=1``, and requires the
    layers ``HARBORRAG_ACL_REQUIRED_LAYERS`` names, all of them when it is unset. A narrowed
    run, such as one with ``-k``, ``--lf``, ``--deselect`` or a subset of the paths, can miss
    a layer and fail too, so leave strict mode off for partial runs. xdist workers are left
    alone, since ``pytest_configure`` refuses a strict run on them.

    Args:
        session: The run, holding the selected tests.

    Raises:
        pytest.UsageError: A required layer has no selected test; the message names it.
    """
    if hasattr(session.config, "workerinput") or not _strict_acl_group(session.config):
        return
    missing = missing_acl_layers(session.items, required=required_acl_layers())
    if missing:
        raise pytest.UsageError(_MISSING_LAYERS + ", ".join(missing))


def require_live_url(variable: str, *, environ: Mapping[str, str] = os.environ) -> str:
    """Return the service URL ``variable`` names; without one, fail under CI and skip elsewhere.

    Call it inside a fixture, so the strict ACL hook sees the skip.

    Args:
        variable: One of ``LIVE_URL_VARIABLES``.
        environ: Where to read ``variable`` and ``CI``.

    Returns:
        The variable's value.
    """
    value = environ.get(variable)
    if not value:
        if environ.get("CI"):
            pytest.fail(f"{variable} is required in CI")
        pytest.skip(f"{variable} is not set")
    return value


def run_on_own_loop[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Run ``coroutine`` to its end on a new event loop in a worker thread.

    Safe from plain code and from inside a running event loop, such as a module-scoped
    async fixture that is the first to request a session fixture built with it.

    Args:
        coroutine: The work to run. It must not need the caller's loop.

    Returns:
        What the coroutine returned.
    """
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result()


@pytest.fixture(scope="session")
def acl_postgres_admin_url() -> sa.URL:
    """Return the disposable PostgreSQL, as a login that may create databases and change roles."""
    from sqlalchemy import make_url

    return make_url(require_live_url(_POSTGRES_URL))


@pytest.fixture(scope="session")
def acl_qdrant_url() -> str:
    """Return the disposable Qdrant, whose collections the tests may create and delete."""
    return require_live_url(_QDRANT_URL)


@pytest.fixture(scope="session")
def acl_falkordb_url() -> str:
    """Return the disposable FalkorDB, whose graphs the tests may create and delete."""
    return require_live_url(_FALKORDB_URL)


@pytest.fixture(scope="session")
def acl_sqlite_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a SQLite file migrated to head once per session, for tests to copy."""
    from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations

    path = tmp_path_factory.mktemp("acl_template") / "control.db"
    run_migrations(f"sqlite+aiosqlite:///{path}")
    return path


def template_database_name(environ: Mapping[str, str] = os.environ) -> str:
    """Return a new name for a session's template database, never the same twice.

    Args:
        environ: Where to read the xdist worker, which the name shows.

    Returns:
        The prefix every template has, the worker and a random suffix, within the 63 bytes
        PostgreSQL keeps of a name.
    """
    worker = environ.get("PYTEST_XDIST_WORKER", "main")
    return f"{_TEMPLATE_PREFIX}{worker}_{secrets.token_hex(8)}"


def make_template_database(admin_url: str, name: str) -> None:
    """Create the template ``name``, dropping what was made of it when that fails.

    The failure is raised either way. A drop that fails too only adds a note to it, so the
    report ends with the first cause.
    """
    from harborrag_runtime.testing.acl_postgres import create_template_database, drop_database

    try:
        run_on_own_loop(create_template_database(admin_url, name))
    except BaseException as failure:
        try:
            run_on_own_loop(drop_database(admin_url, name))
        except Exception as drop_failure:
            failure.add_note(f"dropping {name} failed too: {type(drop_failure).__name__}")
        raise


@pytest.fixture(scope="session")
def acl_postgres_template(acl_postgres_admin_url: sa.URL) -> Iterator[str]:
    """Yield the name of a database migrated to head once per session, which tests copy.

    Every package's tests share it, one per xdist worker, and it is dropped after the
    session. Its name is random, so no other session on the server drops it.

    That does not make two sessions on one server safe. Login roles belong to the whole
    server, and each test that lets the search login in sets a new password, which locks
    another session out of the URL it holds. Run one session that uses the logins per server.
    A session that is killed leaves its template behind on the disposable server.
    """
    from harborrag_runtime.testing.acl_postgres import drop_database

    admin_url = acl_postgres_admin_url.render_as_string(hide_password=False)
    name = template_database_name()
    make_template_database(admin_url, name)
    try:
        yield name
    finally:
        run_on_own_loop(drop_database(admin_url, name))


@pytest_asyncio.fixture
async def acl_postgres_url(
    acl_postgres_admin_url: sa.URL, acl_postgres_template: str
) -> AsyncIterator[sa.URL]:
    """Yield the owner's URL on a fresh copy of the template, dropped after the test."""
    from sqlalchemy import make_url

    from harborrag_runtime.testing.acl_postgres import database_from_template

    admin_url = acl_postgres_admin_url.render_as_string(hide_password=False)
    async with database_from_template(admin_url, acl_postgres_template) as owner_url:
        yield make_url(owner_url)


@pytest_asyncio.fixture
async def search_login_url(acl_postgres_url: sa.URL) -> sa.URL:
    """Return the search login's URL on the test database, with a fresh random password."""
    from sqlalchemy import make_url

    from harborrag_runtime.testing.acl_postgres import enable_search_login

    return make_url(
        await enable_search_login(acl_postgres_url.render_as_string(hide_password=False))
    )
