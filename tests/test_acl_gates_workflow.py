"""The ``acl-gates`` job, the summary that requires it, and the make targets for the e2e suites."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from types import ModuleType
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
LAYERS_BUT_CHAOS = ("unit", "contract", "integration", "graybox", "e2e")
EVERY_LAYER = frozenset({*LAYERS_BUT_CHAOS, "chaos"})
LAYERS_SETTING = "HARBORRAG_ACL_REQUIRED_LAYERS"
MATRIX_VALUE = re.compile(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}")
"""A ``${{ matrix.<key> }}`` expression, the one kind of value the union test can read."""
ACL_RUN = "-m acl"
"""What the ``run`` of a step that runs the ``acl`` group holds."""
RUN_STEP = {"run": f"uv run python -m pytest packages tests {ACL_RUN} -n 0"}
MATRIX_STEP = {**RUN_STEP, "env": {LAYERS_SETTING: "${{ matrix.layers }}"}}
FIVE_LAYERS = ",".join(LAYERS_BUT_CHAOS)
JOB_TIMEOUT_FLOOR = 45
"""The fewest minutes an ``acl-gates`` shard may have; the whole strict group runs for about 30."""
ACL_E2E_LAYERS = "unit,e2e"
"""The layers of ``packages/harborrag-app/tests/acl_e2e``, all that a strict ``make acl-e2e`` runs."""


def _root_conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location("harborrag_root_conftest", ROOT / "conftest.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return jobs


def _needs(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def test_acl_gates_job_runs_the_acl_group_with_strict_skips() -> None:
    """Kills the mutants that drop ``-n 0``, strict mode or one of the three stores.

    Without the FalkorDB service and its URL, the live graph-label test fails under CI.
    Also kills the mutants that drop the Qdrant URL, which fails every live vector test
    under CI, and that cut a shard's timeout below what the whole group needs.
    """
    job = _jobs()["acl-gates"]
    run_steps = [step for step in job["steps"] if "-m acl" in step.get("run", "")]
    images = {service["image"] for service in job["services"].values()}

    assert len(run_steps) == 1
    assert "-n 0" in run_steps[0]["run"]
    assert images == {
        "postgres:15.19-alpine",
        "qdrant/qdrant:v1.18.3",
        "falkordb/falkordb:v4.20.1",
    }
    assert run_steps[0]["env"]["HARBORRAG_ACL_STRICT"] == "1"
    assert run_steps[0]["env"]["HARBORRAG_ACL_TEST_POSTGRES_URL"].startswith(
        "postgresql+asyncpg://"
    )
    assert run_steps[0]["env"]["HARBORRAG_ACL_TEST_FALKORDB_URL"] == "redis://127.0.0.1:6379"
    assert run_steps[0]["env"]["HARBORRAG_ACL_TEST_QDRANT_URL"] == "http://127.0.0.1:6333"
    assert job["timeout-minutes"] >= JOB_TIMEOUT_FLOOR


def _matrix_values(value: str, matrix: dict[str, Any]) -> list[str]:
    """Return ``value``, or each value the matrix gives the key ``${{ matrix.<key> }}`` names.

    An include entry without the key gives an empty value, as GitHub Actions does.
    """
    reference = MATRIX_VALUE.fullmatch(value.strip())
    if reference is None:
        assert "${{" not in value, f"the union test cannot read {value}"
        return [value]
    key = reference.group(1)
    values = [str(entry.get(key, "")) for entry in matrix.get("include", [])]
    values.extend(str(item) for item in matrix.get(key, []))
    assert values, f"the acl-gates matrix gives {key} no value"
    return values


def _setting_for(*scopes: dict[str, Any]) -> str | None:
    """Return the setting from the first scope whose ``env`` holds it, or None."""
    for scope in scopes:
        env = scope.get("env") or {}
        if LAYERS_SETTING in env:
            return str(env[LAYERS_SETTING])
    return None


def _required_layer_union(workflow: dict[str, Any]) -> set[str]:
    """Return every layer the ``acl-gates`` runs of the group require, together.

    Each step that runs ``-m acl`` takes the setting from its own ``env``, else the job's,
    else the workflow's, as GitHub Actions does, and requires every layer without one. A
    ``run`` that names the setting, or a matrix ``exclude``, fails the test, since this
    reader cannot follow either.
    """
    jobs = workflow.get("jobs") or {}
    assert "acl-gates" in jobs, "the workflow has no acl-gates job"
    job = jobs["acl-gates"]
    steps = job.get("steps", [])
    assert not [step for step in steps if LAYERS_SETTING in step.get("run", "")], (
        f"set {LAYERS_SETTING} under env, where this test reads it"
    )
    runs = [step for step in steps if ACL_RUN in step.get("run", "")]
    assert runs, f"no acl-gates step runs {ACL_RUN}"
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    assert "exclude" not in matrix, "the union test cannot follow a matrix exclude"
    conftest = _root_conftest()
    union: set[str] = set()
    for step in runs:
        value = _setting_for(step, job, workflow)
        if value is None:
            union |= EVERY_LAYER
            continue
        for named in _matrix_values(value, matrix):
            union.update(conftest.required_acl_layers({LAYERS_SETTING: named}))
    return union


def _gates(job: dict[str, Any], workflow_env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return a workflow whose ``acl-gates`` job is ``job``, with one run step by default."""
    return {"env": workflow_env or {}, "jobs": {"acl-gates": {"steps": [RUN_STEP], **job}}}


def _shards(*entries: dict[str, str]) -> dict[str, Any]:
    """Return an ``acl-gates`` job whose matrix includes ``entries``, one shard each."""
    return {"strategy": {"matrix": {"include": list(entries)}}, "steps": [MATRIX_STEP]}


def _layered(*layers: str) -> dict[str, Any]:
    """Return an ``acl-gates`` job with one shard per value of ``layers``."""
    return _shards(*({"layers": value} for value in layers))


def _run_with(value: str) -> dict[str, Any]:
    """Return the run step with ``value`` as its own layer setting."""
    return {**RUN_STEP, "env": {LAYERS_SETTING: value}}


def test_acl_gates_runs_require_every_layer_together() -> None:
    """The layers the ``acl-gates`` runs name cover all six, so no shard split drops one.

    Kills the mutants that take a layer out of every shard's ``layers``, and that add a
    shard without its ``layers``, which stops that shard with an empty setting.
    """
    workflow = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))

    matrix = workflow["jobs"]["acl-gates"]["strategy"]["matrix"]
    assert [entry["shard"] for entry in matrix["include"]] == matrix["shard"]
    assert _required_layer_union(workflow) == EVERY_LAYER


@pytest.mark.parametrize(
    ("workflow", "union"),
    [
        (_gates({}), EVERY_LAYER),
        (_gates({}, {LAYERS_SETTING: "unit"}), {"unit"}),
        (_gates({"env": {LAYERS_SETTING: "unit, contract"}}), {"unit", "contract"}),
        (_gates({"steps": [_run_with("e2e")]}), {"e2e"}),
        (_gates(_layered("unit,contract", "integration,graybox", "chaos,e2e")), EVERY_LAYER),
        (_gates(_layered("unit,contract,integration", "graybox,e2e")), set(LAYERS_BUT_CHAOS)),
        (
            _gates({"strategy": {"matrix": {"layers": ["unit", "e2e"]}}, "steps": [MATRIX_STEP]}),
            {"unit", "e2e"},
        ),
        (_gates({"env": {LAYERS_SETTING: "unit"}}, {LAYERS_SETTING: "chaos"}), {"unit"}),
        (
            _gates({"env": {LAYERS_SETTING: "chaos"}, "steps": [_run_with(FIVE_LAYERS)]}),
            set(LAYERS_BUT_CHAOS),
        ),
        (
            _gates({"steps": [{**_run_with("chaos"), "run": "sleep 1"}, _run_with(FIVE_LAYERS)]}),
            set(LAYERS_BUT_CHAOS),
        ),
    ],
    ids=[
        "unset",
        "workflow-env",
        "job-env",
        "step-env",
        "shards",
        "shards-without-chaos",
        "matrix-list",
        "job-over-workflow",
        "step-over-job",
        "only-acl-runs",
    ],
)
def test_layer_union_reads_every_place_a_run_takes_the_setting_from(
    workflow: dict[str, Any], union: frozenset[str] | set[str]
) -> None:
    """Each ``-m acl`` run takes its own, the job's or the workflow's value, and the matrix's.

    Kills the mutants: one of those places not read, so a sharded job reads as unset and
    passes with every layer while its shards cover less; a job or workflow value counted
    beside the step value that overrides it; a step that does not run the group counted.
    """
    assert _required_layer_union(workflow) == union


@pytest.mark.parametrize(
    ("workflow", "error"),
    [
        ({"jobs": {}}, AssertionError),
        (
            _gates({"steps": [{"run": f"export {LAYERS_SETTING}=unit\npytest -m acl"}]}),
            AssertionError,
        ),
        (_gates({"env": {LAYERS_SETTING: "${{ inputs.layers }}"}}), AssertionError),
        (_gates({"steps": [MATRIX_STEP]}), AssertionError),
        (_gates(_shards({"layers": "unit"}, {"shard": "runtime"})), pytest.UsageError),
        (_gates({"env": {LAYERS_SETTING: "bogus"}}), pytest.UsageError),
        (_gates({"steps": [{"run": "echo ready"}]}), AssertionError),
        (
            _gates(
                {
                    "strategy": {"matrix": {"layers": ["unit"], "exclude": []}},
                    "steps": [MATRIX_STEP],
                }
            ),
            AssertionError,
        ),
    ],
    ids=[
        "no-acl-gates-job",
        "set-in-run",
        "other-expression",
        "no-matrix-value",
        "shard-without-value",
        "unknown-layer",
        "no-acl-run",
        "matrix-exclude",
    ],
)
def test_layer_union_fails_on_a_setting_it_cannot_read(
    workflow: dict[str, Any], error: type[Exception]
) -> None:
    """A missing job or run, a value it cannot read, or a bad layer name fails the test.

    Kills the mutants that read such a job as unset, so the union holds every layer.
    """
    with pytest.raises(error):
        _required_layer_union(workflow)


@pytest.mark.parametrize("shard", list(ACL_SHARD_PATHS))
@pytest.mark.parametrize("exit_code", [0, 1])
def test_acl_gates_shard_runs_its_whole_tree_and_reports_a_failure(
    tmp_path: Path, shard: str, exit_code: int
) -> None:
    """Run the step's own script with a stand-in ``uv`` that records what pytest would get.

    Kills the mutants where the ``remaining`` shard loses ``tests``, the ``adapters`` or
    ``runtime`` shard collects one folder of its package, a second ``-m`` narrows the
    group, or the script hides a failing run.
    """
    (step,) = (step for step in _jobs()["acl-gates"]["steps"] if "-m acl" in step.get("run", ""))
    recorded = tmp_path / "arguments"
    uv = tmp_path / "bin/uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > "{recorded}"\nexit {exit_code}\n')
    uv.chmod(0o755)

    finished = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={"PATH": f"{uv.parent}:{os.environ['PATH']}", "SHARD": shard},
        check=False,
    )

    arguments = recorded.read_text(encoding="utf-8").splitlines()
    command = ["run", "--no-sync", "python", "-m", "pytest", *ACL_SHARD_PATHS[shard], "-m", "acl"]
    assert finished.returncode == exit_code
    assert arguments[: len(command)] == command
    assert not [
        argument
        for argument in arguments[len(command) :]
        if argument.startswith(("-m", "-k", "--ignore", "--deselect"))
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


def test_acl_gates_coverage_reaches_the_coverage_gate() -> None:
    """Kills the mutants that drop the ACL group's coverage from the 90% gate.

    The PostgreSQL ACL tests run only in ``acl-gates``, so the gate needs its data.
    """
    jobs = _jobs()
    job = jobs["acl-gates"]
    (run_step,) = (step for step in job["steps"] if "-m acl" in step.get("run", ""))
    uploads = [
        step["with"]["name"] for step in job["steps"] if "upload-artifact" in step.get("uses", "")
    ]

    assert "--cov" in run_step["run"]
    assert uploads == ["covdata-acl-${{ matrix.shard }}-${{ github.run_id }}"]
    assert job["strategy"]["matrix"]["shard"] == ["adapters", "runtime", "remaining"]
    assert run_step["env"]["COVERAGE_FILE"] == "covdata/coverage.acl-${{ matrix.shard }}"
    assert (
        "--ignore=packages/harborrag-adapters --ignore=packages/harborrag-runtime"
        in run_step["run"]
    )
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
