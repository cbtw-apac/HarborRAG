"""The ``acl-gates`` job, the summary that requires it, and the make targets for the e2e suites."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import scripts.acl_e2e_preflight as preflight
import yaml
from scripts import ci_summary

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ROOT = Path(__file__).resolve().parents[1]
TEST_WORKFLOW = ROOT / ".github/workflows/test.yml"
MAKEFILE = ROOT / "Makefile"
SUMMARY_JOB = "test-summary"
_FULL_ONLY_JOBS = frozenset({"build-wheels", "acl-gates", "coverage-gate"})
SKIPPED_JOBS = {
    "full": frozenset(),
    "integration": _FULL_ONLY_JOBS,
    "affected": _FULL_ONLY_JOBS | {"test-integration"},
    "draft": _FULL_ONLY_JOBS | {"test-integration"},
    "tooling": _FULL_ONLY_JOBS | {"test-integration", "test-packages"},
}
"""The jobs each test scope skips; every other job of the workflow must succeed."""
ACL_SHARD_PATHS = {
    "adapters": ["packages/harborrag-adapters"],
    "runtime": ["packages/harborrag-runtime"],
    "remaining": [
        "packages",
        "tests",
        "--ignore=packages/harborrag-adapters",
        "--ignore=packages/harborrag-runtime",
    ],
}
"""What each ``acl-gates`` shard collects; together, every package and the root tests."""
LAYERS_SETTING = "HARBORRAG_ACL_REQUIRED_LAYERS"
ACL_PASSES = (("acl and not integration", "4"), ("acl and integration", "0"))
"""The marker and worker count of each run of a shard; together, the whole ``acl`` group."""
GROUP_STEP = "Run the ACL group with coverage"
LAYERS_STEP = "Check that the ACL group holds every test layer"
JOB_TIMEOUT_FLOOR = 45
"""The fewest minutes an ``acl-gates`` shard may have; the whole strict group runs for about 30."""
ACL_E2E_LAYERS = "unit,e2e"
"""The layers of ``packages/harborrag-app/tests/acl_e2e``, all that a strict ``make acl-e2e`` runs."""


def _jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return jobs


def _needs(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def _acl_step(name: str) -> dict[str, Any]:
    """Return the one ``acl-gates`` step called ``name``."""
    (step,) = (step for step in _jobs()["acl-gates"]["steps"] if step.get("name") == name)
    found: dict[str, Any] = step
    return found


def _pytest_calls(
    step: dict[str, Any], tmp_path: Path, *exit_codes: int, shard: str = "runtime"
) -> tuple[int, list[list[str]]]:
    """Run the step's own script with a stand-in ``uv``.

    Args:
        step: The workflow step.
        tmp_path: Where the stand-in and its record go.
        *exit_codes: What each call of the stand-in returns, in order.
        shard: The ``SHARD`` the script sees.

    Returns:
        The script's exit code, and the arguments pytest would get in each call.
    """
    recorded = tmp_path / "calls"
    codes = tmp_path / "codes"
    codes.write_text("".join(f"{code}\n" for code in exit_codes), encoding="utf-8")
    uv = tmp_path / "bin/uv"
    uv.parent.mkdir()
    uv.write_text(
        f'#!/bin/bash\n(printf "%s\\n" "$@"; echo END) >> "{recorded}"\n'
        f'code=$(head -n 1 "{codes}")\nsed -i 1d "{codes}"\nexit "$code"\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)

    finished = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={"PATH": f"{uv.parent}:{os.environ['PATH']}", "SHARD": shard},
        check=False,
    )

    prefix = ["run", "--no-sync", "python", "-m", "pytest"]
    calls = [
        call.splitlines() for call in recorded.read_text(encoding="utf-8").split("END\n") if call
    ]
    assert all(call[: len(prefix)] == prefix for call in calls)
    return finished.returncode, [call[len(prefix) :] for call in calls]


def test_acl_gates_job_runs_the_acl_group_with_strict_skips() -> None:
    """Kills the mutants that drop strict mode or one of the three stores.

    Without the FalkorDB service and its URL, the live graph-label test fails under CI.
    Also kills the mutants that drop the Qdrant URL, which fails every live vector test
    under CI, and that cut a shard's timeout below what the whole group needs.
    """
    job = _jobs()["acl-gates"]
    env = _acl_step(GROUP_STEP)["env"]
    images = {service["image"] for service in job["services"].values()}

    assert images == {
        "postgres:15.19-alpine",
        "qdrant/qdrant:v1.18.3",
        "falkordb/falkordb:v4.20.1",
    }
    assert env["HARBORRAG_ACL_STRICT"] == "1"
    assert env["HARBORRAG_ACL_TEST_POSTGRES_URL"].startswith("postgresql+asyncpg://")
    assert env["HARBORRAG_ACL_TEST_FALKORDB_URL"] == "redis://127.0.0.1:6379"
    assert env["HARBORRAG_ACL_TEST_QDRANT_URL"] == "http://127.0.0.1:6333"
    assert job["timeout-minutes"] >= JOB_TIMEOUT_FLOOR


def test_one_acl_gates_shard_requires_every_layer_of_the_whole_group(tmp_path: Path) -> None:
    """The passes select part of the group, which skips the layer check, so a step makes it.

    Kills the mutants: the step dropped or left to a shard that does not exist; strict mode
    off, or a marker other than ``acl`` exactly, which both turn the check off; the paths
    narrowed; a layer setting anywhere above the step, which requires fewer than all six.
    """
    workflow = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["acl-gates"]
    step = _acl_step(LAYERS_STEP)

    returned, calls = _pytest_calls(step, tmp_path, 4)

    assert returned == 4
    assert [call[:6] for call in calls] == [["packages", "tests", "-m", "acl", "-n", "0"]]
    assert "--collect-only" in calls[0]
    assert not [argument for argument in calls[0] if argument.startswith(("-k", "--ignore"))]
    assert step["env"] == {"HARBORRAG_ACL_STRICT": "1"}
    assert not [scope for scope in (workflow, job) if LAYERS_SETTING in (scope.get("env") or {})]
    assert step["if"] == "matrix.shard == 'runtime'"
    assert "runtime" in job["strategy"]["matrix"]["shard"]


@pytest.mark.parametrize("shard", list(ACL_SHARD_PATHS))
@pytest.mark.parametrize("exit_codes", [(0, 0), (1, 0), (0, 1)], ids=["pass", "first", "second"])
def test_acl_gates_shard_runs_its_whole_tree_and_reports_a_failure(
    tmp_path: Path, shard: str, exit_codes: tuple[int, int]
) -> None:
    """Both passes cover the shard's tree, split by one marker, and either can fail the job.

    Kills the mutants where the ``remaining`` shard loses ``tests``, the ``adapters`` or
    ``runtime`` shard collects one folder of its package, the passes leave out or repeat a
    test, the integration tests share the live stores between workers, a failing first pass
    hides the second, or the script hides a failing pass.
    """
    returned, calls = _pytest_calls(_acl_step(GROUP_STEP), tmp_path, *exit_codes, shard=shard)

    selections = [[*ACL_SHARD_PATHS[shard], "-m", marker, "-n", n] for marker, n in ACL_PASSES]
    assert returned == max(exit_codes)
    assert [call[: len(selections[0])] for call in calls] == selections
    assert not [
        argument
        for call in calls
        for argument in call[len(selections[0]) :]
        if argument.startswith(("-m", "-k", "-n", "--ignore", "--deselect"))
    ]


def test_no_job_of_the_test_workflow_may_fail_quietly() -> None:
    """Kills the mutant where ``continue-on-error`` makes a red job count as a success.

    GitHub gives such a job the result ``success`` in ``needs``, so the summary passes. The
    same setting on a step of ``acl-gates`` hides the failure from the job itself.
    """
    jobs = _jobs()

    quiet = [name for name, job in jobs.items() if "continue-on-error" in job]
    quiet += [
        step.get("name", step.get("uses", "a step"))
        for step in jobs["acl-gates"]["steps"]
        if "continue-on-error" in step
    ]

    assert quiet == []


def test_acl_gates_coverage_reaches_the_coverage_gate(tmp_path: Path) -> None:
    """Kills the mutants that drop the ACL group's coverage from the 90% gate.

    The PostgreSQL ACL tests run only in ``acl-gates``, so the gate needs its data. Without
    ``--cov-append`` the second pass erases what the first one measured.
    """
    jobs = _jobs()
    job = jobs["acl-gates"]
    step = _acl_step(GROUP_STEP)
    uploads = [
        step["with"]["name"] for step in job["steps"] if "upload-artifact" in step.get("uses", "")
    ]

    _, calls = _pytest_calls(step, tmp_path, 0, 0)

    assert ["--cov" in call for call in calls] == [True, True]
    assert ["--cov-append" in call for call in calls] == [False, True]
    assert uploads == ["covdata-acl-${{ matrix.shard }}-${{ github.run_id }}"]
    assert job["strategy"]["matrix"]["shard"] == list(ACL_SHARD_PATHS)
    assert step["env"]["COVERAGE_FILE"] == "covdata/coverage.acl-${{ matrix.shard }}"
    assert "acl-gates" in _needs(jobs["coverage-gate"])


def test_every_needs_entry_names_a_job() -> None:
    """Kills the mutant where a merge leaves ``needs`` naming a renamed job.

    GitHub rejects such a workflow file, so none of its jobs run.
    """
    jobs = _jobs()

    unknown = {name: missing for name, job in jobs.items() if (missing := _needs(job) - set(jobs))}

    assert unknown == {}


@pytest.mark.parametrize("scope", list(SKIPPED_JOBS))
def test_test_summary_fails_when_any_job_fails(
    scope: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the actual summary and website artifact for every upstream failure."""
    jobs = _jobs()
    summary = jobs[SUMMARY_JOB]
    check = summary["steps"][1]
    assert check["env"]["JOB_RESULTS"] == "${{ toJSON(needs) }}"
    assert check["run"] == "python3 -m scripts.ci_summary"
    assert (
        summary["if"]
        == "always() && (github.event.action != 'edited' || github.event.changes.base)"
    )
    assert _needs(summary) == set(jobs) - {SUMMARY_JOB}

    monkeypatch.chdir(tmp_path)
    for name in ("GITHUB_RUN_ID", "GITHUB_SHA", "GITHUB_REF_NAME", "GITHUB_STEP_SUMMARY"):
        monkeypatch.setenv(name, name)
    needs: dict[str, Any] = {
        job: {"result": "skipped" if job in SKIPPED_JOBS[scope] else "success"}
        for job in _needs(summary)
    }
    needs["plan"]["outputs"] = {"scope": scope}
    monkeypatch.setenv("JOB_RESULTS", json.dumps(needs))
    ci_summary.main()
    status = tmp_path / "test-results/status.json"
    assert json.loads(status.read_text())["overall_status"] == "success"
    for job, details in needs.items():
        for result in {"success", "failure", "skipped", "cancelled"} - {details["result"]}:
            altered = {**needs, job: {**details, "result": result}}
            monkeypatch.setenv("JOB_RESULTS", json.dumps(altered))
            with pytest.raises(SystemExit):
                ci_summary.main()
            assert json.loads(status.read_text())["overall_status"] == "failure"


@pytest.mark.parametrize(
    ("api_url", "mcp_url", "expected"),
    [
        ("", "", ["packages/harborrag-app/tests/acl_e2e -m acl"]),
        ("http://api", "", ["packages/harborrag-app/tests/acl_e2e -m acl"]),
        ("", "http://mcp", ["packages/harborrag-app/tests/acl_e2e -m acl"]),
        (
            "http://api",
            "http://mcp",
            ["packages/harborrag-app/tests/acl_e2e -m acl", "tests/acl -m e2e"],
        ),
    ],
)
def test_make_acl_e2e_adds_the_parity_suite_only_when_both_urls_are_set(
    api_url: str, mcp_url: str, expected: list[str]
) -> None:
    """Without both URLs the parity suite has no ``stack`` world, and pytest exits 5."""
    printed = subprocess.run(
        ["make", "--dry-run", "--no-print-directory", "acl-e2e", "PYTEST=pytest"],
        cwd=ROOT,
        env={
            "PATH": os.environ["PATH"],
            "HARBORRAG_E2E_API_URL": api_url,
            "HARBORRAG_E2E_MCP_URL": mcp_url,
        },
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    assert [line.partition(" -n 0")[0] for line in printed.splitlines()] == [
        f"pytest {selection}" for selection in expected
    ]


@pytest.mark.parametrize(
    ("api_url", "setting"), [("", ACL_E2E_LAYERS), ("http://api", None)], ids=["here", "stack"]
)
def test_make_acl_e2e_names_its_layers_only_when_strict(api_url: str, setting: str | None) -> None:
    """The in-process run is strict, so it names the two layers its folder holds.

    Kills the mutant without the setting: the strict ``-m acl`` run then requires all six
    layers and stops before its first test.
    """
    exported = subprocess.run(
        ["make", "--no-print-directory", "acl-e2e", "PYTEST=env #"],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "HARBORRAG_E2E_API_URL": api_url},
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    environ = dict(line.split("=", 1) for line in exported.splitlines() if "=" in line)

    assert environ.get("HARBORRAG_ACL_STRICT") == (None if setting is None else "1")
    assert environ.get(LAYERS_SETTING) == setting


def _recipe(target: str) -> list[str]:
    """Return the commands of a Makefile target, each continued line joined to its command."""
    lines = MAKEFILE.read_text(encoding="utf-8").splitlines()
    commands: list[str] = []
    pending = ""
    for line in lines[lines.index(f"{target}:") + 1 :]:
        if not line.startswith("\t"):
            break
        text = line.strip()
        if text.endswith("\\"):
            pending += text.removesuffix("\\")
            continue
        commands.append(pending + text)
        pending = ""
    return commands


def test_make_acl_e2e_stack_resets_then_runs_the_e2e_group() -> None:
    """``make acl-e2e-stack`` checks the stack, resets the canary tenants, then runs the suites.

    Kills the mutants: the reset before the preflight, so the CLI migrates a database the
    images were not built for; the reset dropped, so the suites read keys a reset revoked;
    the suites run under the caller's strict mode, which fails the cases a stack skips;
    default URLs the preflight does not check; the target missing from ``.PHONY`` or help.
    """
    phony = next(
        line
        for line in MAKEFILE.read_text(encoding="utf-8").splitlines()
        if line.startswith(".PHONY:")
    )

    preflight_command, reset, suites = _recipe("acl-e2e-stack")

    assert preflight_command == "$(PYTHON) scripts/acl_e2e_preflight.py"
    assert reset == "$(PYTHON) -m harborrag_app.cli.main acl canary-reset --yes"
    assert suites.startswith("HARBORRAG_ACL_STRICT=0 ")
    assert (
        f"HARBORRAG_E2E_API_URL=$${{HARBORRAG_E2E_API_URL:-{preflight.DEFAULT_API_URL}}}" in suites
    )
    assert (
        f"HARBORRAG_E2E_MCP_URL=$${{HARBORRAG_E2E_MCP_URL:-{preflight.DEFAULT_MCP_URL}}}" in suites
    )
    assert suites.endswith(
        '$(PYTEST) packages/harborrag-app/tests/acl_e2e tests/acl -m "e2e and acl" -n 0 '
        "-p no:cacheprovider"
    )
    assert "acl-e2e-stack" in phony.split()
    assert "make acl-e2e-stack" in MAKEFILE.read_text(encoding="utf-8")
