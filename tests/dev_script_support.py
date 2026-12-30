"""Set up a throwaway checkout that runs the real dev.sh against a fake docker."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV_SCRIPT = ROOT / "scripts/deployment/dev.sh"
DEV_CHECKS = ROOT / "scripts/deployment/common/dev-checks.sh"
# Files dev.sh reads when 'up' or 'api' refreshes the MCP server's read-only accounts.
MCP_ACCESS_INPUTS = (
    "deploy/compose/rustfs/mcp-reader-policy.json",
    "scripts/deployment/common/mcp-rustfs-user.sh",
)


def bootstrap_project(
    tmp_path: Path, *, database_volume: bool
) -> Callable[[], subprocess.CompletedProcess[str]]:
    """Copy dev.sh and the env templates; return a runner of ``bootstrap`` with a fake docker.

    The fake docker answers ``volume inspect`` as if the database volume exists or not.
    """
    script = tmp_path / "scripts/deployment/dev.sh"
    script.parent.mkdir(parents=True)
    script.write_text(DEV_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    copy_dev_checks(script)
    for template in (ROOT / "env-example").glob(".env.*.example"):
        target = tmp_path / "env-example" / template.name
        target.parent.mkdir(exist_ok=True)
        target.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(f"#!/usr/bin/env sh\nexit {0 if database_volume else 1}\n", encoding="utf-8")
    docker.chmod(0o755)
    environ = {"PATH": f"{fake_bin}:{os.environ['PATH']}"}

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script), "bootstrap"],
            cwd=tmp_path,
            env=environ,
            capture_output=True,
            check=False,
            text=True,
        )

    return run


def copy_dev_checks(script: Path) -> None:
    """Place dev.sh's sourced checks, and the MCP account inputs it pipes, by a copied dev.sh."""
    checks = script.parent / "common/dev-checks.sh"
    checks.parent.mkdir(exist_ok=True)
    checks.write_text(DEV_CHECKS.read_text(encoding="utf-8"), encoding="utf-8")
    project = script.parents[2]
    for relative in MCP_ACCESS_INPUTS:
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
