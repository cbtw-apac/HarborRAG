"""Shared fixtures for the runtime suite."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

SHELL_VARIABLES = (
    "HARBORRAG_LOCAL_SOURCE_ROOT",
    "HARBORRAG_TENANT_ID",
    "HARBORRAG_INGESTION_TENANT_ID",
    "HARBORRAG_CORPUS_ACCESS_MODE",
    "HARBORRAG_CORPUS_SHARED_TENANT_ID",
)
"""Variables a developer's shell may export that change how runtime settings load.

The last two belong to the shared-tenant access removed in 2.1.0, and refuse the start.
"""


@pytest.fixture(autouse=True)
def _isolated_from_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the variables a developer's shell may export.

    A test that needs one of them sets it.
    """
    for name in SHELL_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sandbox_runner() -> Callable[[], SandboxedWorkflowRunner]:
    """Build a Temporal sandbox runner that passes ``beartype`` through.

    The sandbox re-imports a workflow's dependency chain in a restricted interpreter.
    ``beartype``, which ``fastmcp`` pulls in when the MCP server's suite shares this
    process, fails that re-import with a circular ``ImportError``. A Temporal worker never
    imports fastmcp, so passing the module through reuses the copy already imported.
    """
    restrictions = SandboxRestrictions.default.with_passthrough_modules("beartype")
    return lambda: SandboxedWorkflowRunner(restrictions=restrictions)
