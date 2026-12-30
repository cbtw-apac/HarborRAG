"""The ``test-integration`` job collects only the integration directories, and misses no test."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.workflow]

ROOT = Path(__file__).resolve().parents[1]
TEST_WORKFLOW = ROOT / ".github/workflows/test.yml"
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
"""``python_files`` in pyproject.toml."""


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
    directories = list(ROOT.glob("packages/*/tests/**/integration/"))
    modules = _integration_modules()

    outside = [
        path.relative_to(ROOT).as_posix()
        for path in modules
        if not any(path.is_relative_to(directory) for directory in directories)
    ]

    assert any(path.name == "test_connection_repository.py" for path in modules)
    assert outside == []


@pytest.mark.parametrize(
    ("scope", "packages", "expected"),
    [
        ("integration", "harborrag-engine harborrag", {"test_engine"}),
        (
            "full",
            "harborrag-engine harborrag-adapters",
            {"test_engine", "test_adapter", "test_postgresql"},
        ),
    ],
)
def test_integration_step_selects_only_planned_packages(
    tmp_path: Path, scope: str, packages: str, expected: set[str]
) -> None:
    """Run the workflow shell and pytest against disposable suites with no live services."""
    for package, name in [("engine", "engine"), ("adapters", "adapter")]:
        directory = tmp_path / f"packages/harborrag-{package}/tests/repositories/integration"
        directory.mkdir(parents=True)
        (directory / f"test_{name}.py").write_text(
            f"import pytest\n@pytest.mark.integration\ndef test_{name}(): pass\n"
        )
        if package == "adapters":
            (directory / "test_mcp_api_keys_repository.py").write_text(
                "def test_postgresql(): pass\ndef test_sqlite(): assert False\n"
            )
    # Use the current test interpreter, including pytest-cov and xdist.
    script = _integration_run().replace("uv run --no-sync python", '"$PYTHON"')
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHON": sys.executable,
            "PACKAGES": packages,
            "SCOPE": scope,
            "COVERAGE_FILE": "covdata/coverage.integration",
        },
        check=True,
    )
    cases = {
        case.attrib["name"]
        for path in (tmp_path / "junit").glob("*.xml")
        for case in ElementTree.parse(path).iter("testcase")
    }
    assert cases == expected
    assert (tmp_path / "covdata/coverage.integration").is_file() == (scope == "full")
