"""Fixtures of the runtime ACL tests: the Qdrant each test runs on and the canary world."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from harborrag_runtime.testing.acl_world import CanarySearchWorld, canary_search_world

ACL_QDRANT_URL_ENV = "HARBORRAG_ACL_TEST_QDRANT_URL"
"""Names a disposable Qdrant whose collections the tests may create and delete."""


@pytest.fixture(scope="session")
def acl_qdrant_url() -> str:
    """Return the disposable Qdrant named by the environment, or skip without one.

    The skip sits in a fixture so the strict ACL hook sees it. Under CI a missing
    variable fails the test instead.
    """
    value = os.environ.get(ACL_QDRANT_URL_ENV)
    if not value:
        if os.environ.get("CI"):
            pytest.fail(f"{ACL_QDRANT_URL_ENV} is required in CI")
        pytest.skip(f"{ACL_QDRANT_URL_ENV} is not set")
    return value


@pytest.fixture(
    params=[
        pytest.param(
            "embedded",
            marks=[
                pytest.mark.graybox,
                pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
            ],
        ),
        pytest.param("server", marks=pytest.mark.integration),
    ]
)
def qdrant_url(request: pytest.FixtureRequest) -> str | None:
    """Return the Qdrant a canary world opens on: ``None`` for embedded, else the server's URL."""
    if request.param == "embedded":
        return None
    return str(request.getfixturevalue("acl_qdrant_url"))


@pytest_asyncio.fixture
async def world(qdrant_url: str | None) -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on the parametrized Qdrant, removed afterwards."""
    async with canary_search_world(qdrant_url=qdrant_url) as opened:
        yield opened
