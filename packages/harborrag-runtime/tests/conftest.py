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


@pytest.fixture(autouse=True)
def _beartype_passes_through_every_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass ``beartype`` through every Temporal sandbox the suite builds.

    The sandbox re-imports a workflow's dependency chain in a restricted
    interpreter. ``beartype`` -- pulled in by ``fastmcp``, which the MCP
    server's suite imports into the same process -- installs an import hook
    that does not survive that: its ``claw`` submodule is left partially
    initialized and the re-import fails with a circular ``ImportError``.
    Nothing about the workflows is at fault, and a Temporal worker never
    imports fastmcp, so this is an artefact of sharing one interpreter across
    suites rather than a defect these tests should report. Passing the module
    through makes the sandbox reuse the copy already imported, which is what
    passthrough is for.

    Patching the default reaches the production ``workflow_sandbox_runner`` and
    the workers tests start, not only runners built here. Left to those, a
    workflow that failed validation was never picked up, and the test awaiting
    it hung.
    """

    monkeypatch.setattr(
        SandboxRestrictions,
        "default",
        SandboxRestrictions.default.with_passthrough_modules("beartype"),
    )


@pytest.fixture
def sandbox_runner() -> Callable[[], SandboxedWorkflowRunner]:
    """Build a Temporal sandbox runner with the suite's default restrictions."""

    return lambda: SandboxedWorkflowRunner(restrictions=SandboxRestrictions.default)
