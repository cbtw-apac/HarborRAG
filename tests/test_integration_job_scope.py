"""The ``test-integration`` job collects only the integration directories, and misses no test."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.workflow]

ROOT = Path(__file__).resolve().parents[1]
TEST_WORKFLOW = ROOT / ".github/workflows/test.yml"
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
"""``python_files`` in pyproject.toml."""
SCOPED_RUN = re.compile(r"pytest (?P<glob>packages/\S*integration/) -m \"integration and not acl\"")


def _integration_run() -> str:
    """Return the ``run`` script of the step that runs the integration tests."""
    job = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["test-integration"]
    (run,) = (
        step["run"] for step in job["steps"] if "integration and not acl" in step.get("run", "")
    )
    return str(run)


def _integration_modules() -> list[Path]:
    """Return the package test modules that mark tests ``integration`` and are not ACL tests.

    ACL tests run in ``acl-gates``, which selects them by the ``acl`` mark from the
    whole tree, so only the other integration tests depend on the directory scope.
    """
    modules = {
        path
        for pattern in TEST_FILE_PATTERNS
        for path in ROOT.glob(f"packages/*/tests/**/{pattern}")
    }
    return sorted(
        path
        for path in modules
        if "mark.integration" in (source := path.read_text(encoding="utf-8"))
        and "mark.acl" not in source
    )


def test_every_integration_test_is_inside_the_collected_directories() -> None:
    """Kills the mutant where an integration test lands outside an ``integration`` directory.

    The job collects only the directories its glob names, so such a test would be
    deselected by the package jobs and never collected here.
    """
    run = _integration_run()
    match = SCOPED_RUN.search(run)
    assert match is not None
    assert "shopt -s globstar" in run
    directories = [path for path in ROOT.glob(match["glob"].rstrip("/")) if path.is_dir()]
    modules = _integration_modules()

    outside = [
        path.relative_to(ROOT).as_posix()
        for path in modules
        if not any(path.is_relative_to(directory) for directory in directories)
    ]

    assert any(path.name == "test_connection_repository.py" for path in modules)
    assert outside == []
