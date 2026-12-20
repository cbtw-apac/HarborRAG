"""Repository-wide pytest setup, loaded before every package's own conftest.

It also serves the disposable services the live ACL tests of every package share, and a
SQLite database migrated once per session for the SQL tests to copy. A live fixture skips
without its service, or fails under CI, inside the fixture, so the strict ACL hook sees the
skip. Heavy imports stay inside the fixtures, and no fixture prints a URL, since each one
carries a password.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Coroutine, Generator, Iterator, Mapping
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

_ACL_MARKER = "acl"
_STRICT_ON = "1"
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
    ``transformers`` normally.
    """
    if "transformers" in sys.modules:
        return
    sys.modules["transformers"] = None  # type: ignore[assignment]
    try:
        import langchain_core.language_models.base  # noqa: F401
    except ImportError:
        pass  # LangChain is optional for some installs; nothing to pre-import.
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


def pytest_configure(config: pytest.Config) -> None:
    """Read ``HARBORRAG_ACL_STRICT`` once, before a fixture can clear it."""
    config.stash[_STRICT_KEY] = os.environ.get(ACL_STRICT_ENV) == _STRICT_ON


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Apply ``fail_skipped_acl_test`` to each report when strict mode is on."""
    report = yield
    fail_skipped_acl_test(item, report, strict=item.config.stash.get(_STRICT_KEY, False))
    return report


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


@pytest.fixture(scope="session")
def acl_postgres_template(acl_postgres_admin_url: sa.URL) -> Iterator[str]:
    """Yield the name of a database migrated to head once per session, which tests copy.

    Every package's tests share it, one per xdist worker, and it is dropped after the session.
    """
    from harborrag_runtime.testing.acl_postgres import create_template_database, drop_database

    admin_url = acl_postgres_admin_url.render_as_string(hide_password=False)
    name = f"{_TEMPLATE_PREFIX}{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
    run_on_own_loop(create_template_database(admin_url, name))
    yield name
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
