"""Process-local defaults for MCP server tests.

Tests patch ``fastmcp.server.dependencies.get_access_token``, but fastmcp imports its
sessions module lazily, and that module binds the function by name. Imported first inside
a patched test, it would keep the fake for the rest of the worker, so it is imported here
to pin the real one.
"""

from __future__ import annotations

from pathlib import Path

import fastmcp.server.sessions  # noqa: F401
import pytest

SHELL_VARIABLES = (
    "HARBORRAG_LOCAL_SOURCE_ROOT",
    "HARBORRAG_TENANT_ID",
    "HARBORRAG_INGESTION_TENANT_ID",
    "HARBORRAG_MCP_KEY_STORE",
    "HARBORRAG_MCP_KEYS_PATH",
    "HARBORRAG_MCP_READER_TENANT_ID",
)
"""Variables a developer's shell may export that change how a test server starts.

The last three belong to the key file and tenant binding removed in 2.1.0, which a shell
set up for an earlier release may still export.
"""


@pytest.fixture(autouse=True)
def _isolated_from_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the variables a developer's shell may export; a test that needs one sets it."""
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
