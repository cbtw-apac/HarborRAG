"""The session's one end-to-end target: a running stack, or the app in this process.

With ``HARBORRAG_E2E_API_URL`` set, every test runs against that stack, with the keys of its
last canary reset. Otherwise the app runs in this process over the live canary world, on
the disposable PostgreSQL and Qdrant the root ``conftest.py`` names; without them the
fixture skips, or fails under CI. One world serves the whole session, so every test runs in
the session's event loop, and a test that changes the world puts it back before it ends.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from e2e_in_process import InProcessStores, LiveServices, apply_environment, in_process_target
from e2e_stack import API_URL_VARIABLE, stack_target
from e2e_target import E2eTarget


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def target(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[E2eTarget]:
    """Yield the session's target: the stack ``HARBORRAG_E2E_API_URL`` names, or this process.

    The in-process target requests the disposable services only when no stack is named, so
    a stack run needs none of them.
    """
    api_url = os.environ.get(API_URL_VARIABLE)
    if api_url:
        async with stack_target(api_url.rstrip("/")) as stack:
            yield stack
        return
    services = LiveServices(
        postgres_admin_url=request.getfixturevalue("acl_postgres_admin_url").render_as_string(
            hide_password=False
        ),
        postgres_template=request.getfixturevalue("acl_postgres_template"),
        qdrant_url=request.getfixturevalue("acl_qdrant_url"),
    )
    async with in_process_target(services, tmp_path_factory.mktemp("acl_e2e")) as in_process:
        yield in_process


@pytest.fixture(autouse=True)
def _in_process_environment(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point every endpoint at the world's services or a closed port, for each test only.

    The variables apply while the session's app is built and during each test that uses the
    target, never to tests of other folders, so ``/readyz`` and the app's lazily read
    settings never reach a development stack.
    """
    if "target" not in request.fixturenames:
        return
    stores = request.getfixturevalue("target").stores
    if isinstance(stores, InProcessStores):
        apply_environment(monkeypatch, stores.environment)
