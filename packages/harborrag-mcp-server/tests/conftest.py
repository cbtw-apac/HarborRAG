"""Process-local defaults for MCP server tests, and the canary world the ACL tests share.

Tests patch ``fastmcp.server.dependencies.get_access_token``, but fastmcp imports its
sessions module lazily, and that module binds the function by name. Imported first inside
a patched test, it would keep the fake for the rest of the worker, so it is imported here
to pin the real one. The canary world fixtures import the world inside each fixture, so
tests that need no world never load it; the disposable Qdrant comes from the root
``conftest.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

import fastmcp.server.sessions  # noqa: F401
import pytest
import pytest_asyncio

if TYPE_CHECKING:
    from acl_support import ManualClock

    from harborrag_runtime.testing.acl_world import CanarySearchWorld

SHELL_VARIABLES = (
    "HARBORRAG_LOCAL_SOURCE_ROOT",
    "HARBORRAG_TENANT_ID",
    "HARBORRAG_INGESTION_TENANT_ID",
    "HARBORRAG_MCP_KEY_STORE",
    "HARBORRAG_MCP_KEYS_PATH",
    "HARBORRAG_MCP_READER_TENANT_ID",
    "HARBORRAG_CORPUS_ACCESS_MODE",
    "HARBORRAG_CORPUS_SHARED_TENANT_ID",
)
"""Variables a developer's shell may export that change how a test server starts.

The last five belong to the key file, the tenant binding and the shared-tenant access
removed in 2.1.0, which a shell set up for an earlier release may still export.
"""


@pytest.fixture(autouse=True)
def _isolated_from_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the variables a developer's shell may export.

    A test that needs one of them sets it.
    """
    for name in SHELL_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolated_audit_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep CLI audit output inside each test's temporary directory.

    Test modules import the server during collection, before fixtures run, so the
    environment alone cannot reach its process-wide audit log, which is replaced too.
    """
    audit_path = tmp_path / "mcp-audit.jsonl"
    monkeypatch.setenv("HARBORRAG_MCP_AUDIT_PATH", str(audit_path))

    import harborrag_mcp_server.server.server as server_module
    from harborrag_mcp_server.audit import McpAuditLog

    monkeypatch.setattr(server_module, "_default_audit_log", McpAuditLog(path=audit_path))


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


@pytest.fixture
def clock() -> ManualClock:
    """Return the clock of the world's key cache."""
    from acl_support import ManualClock

    return ManualClock()


@pytest_asyncio.fixture
async def world(qdrant_url: str | None, clock: ManualClock) -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on the parametrized Qdrant, removed afterwards."""
    from harborrag_runtime.testing.acl_world import canary_search_world

    async with canary_search_world(qdrant_url=qdrant_url, monotonic=clock.monotonic) as opened:
        yield opened
