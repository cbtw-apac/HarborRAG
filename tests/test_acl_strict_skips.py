"""The strict-skip hook in the root conftest and the ``acl-gates`` job that turns it on."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml
from scripts import ci_summary

pytestmark = [pytest.mark.unit, pytest.mark.acl]
pytest_plugins = ["pytester"]

ROOT = Path(__file__).resolve().parents[1]
TEST_WORKFLOW = ROOT / ".github/workflows/test.yml"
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
SKIP_REASON = "no PostgreSQL configured"
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
"""``python_files`` in pyproject.toml."""
POSTGRES_URL_NAMES = frozenset(
    {"ACL_POSTGRES_URL_ENV", "_POSTGRES_URL", "HARBORRAG_ACL_TEST_POSTGRES_URL"}
)
"""How a conftest fixture names the test PostgreSQL URL; a fixture that reads it roots the set."""
KNOWN_POSTGRES_FIXTURES = frozenset({"acl_postgres_admin_url", "permission_world"})
"""Fixtures the derivation must find, so a walk that stops early cannot pass."""
KNOWN_POSTGRES_MODULES = frozenset(
    {"test_access_roles_postgres.py", "test_permission_reader_contract.py"}
)
"""Modules the scan must find, so a wrong root cannot pass with nothing scanned."""
_FIXTURE_CALLS = frozenset({"usefixtures", "getfixturevalue"})
_IMPORT_TIME_SKIPS = frozenset({"skip", "importorskip"})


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


def _report(*, when: str, outcome: str = "skipped", xfail: bool = False) -> SimpleNamespace:
    report = SimpleNamespace(
        when=when, outcome=outcome, longrepr=("path.py", 12, f"Skipped: {SKIP_REASON}")
    )
    if xfail:
        report.wasxfail = "declared"
    return report


def _acl_item() -> SimpleNamespace:
    return SimpleNamespace(get_closest_marker=lambda name: object() if name == "acl" else None)


def _plain_item() -> SimpleNamespace:
    return SimpleNamespace(get_closest_marker=lambda name: None)


@pytest.mark.parametrize("phase", ["setup", "call"])
def test_skipped_acl_test_fails_under_strict(phase: str) -> None:
    """Kills the mutant where the hook returns early and lets a skip stay green."""
    report = _report(when=phase)

    _root_conftest().fail_skipped_acl_test(_acl_item(), report, strict=True)

    assert report.outcome == "failed"
    assert report.longrepr == f"acl test skipped under HARBORRAG_ACL_STRICT=1: {SKIP_REASON}"


def test_skipped_acl_test_passes_through_without_strict() -> None:
    """Kills the mutant where the hook fires outside strict mode."""
    report = _report(when="call")

    _root_conftest().fail_skipped_acl_test(_acl_item(), report, strict=False)

    assert report.outcome == "skipped"


def test_skipped_non_acl_test_untouched_under_strict() -> None:
    """Kills the mutant where the hook ignores the acl marker and fails every skip."""
    report = _report(when="call")

    _root_conftest().fail_skipped_acl_test(_plain_item(), report, strict=True)

    assert report.outcome == "skipped"


def test_xfailed_acl_test_untouched_under_strict() -> None:
    """Kills the mutant where the hook also fails a declared xfail."""
    report = _report(when="call", xfail=True)

    _root_conftest().fail_skipped_acl_test(_acl_item(), report, strict=True)

    assert report.outcome == "skipped"


def test_passed_acl_test_untouched_under_strict() -> None:
    """Kills the mutant where the hook fails any acl report, skipped or not."""
    report = _report(when="call", outcome="passed")

    _root_conftest().fail_skipped_acl_test(_acl_item(), report, strict=True)

    assert report.outcome == "passed"


def test_strict_hook_fails_a_skipping_acl_test_in_a_real_run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills the mutants where the hook is never registered or rereads a cleared flag.

    The second acl test clears ``HARBORRAG_ACL_STRICT`` in a fixture before it
    skips, as a fixture that resets every ``HARBORRAG_*`` variable would.
    """
    pytester.makeconftest(ROOT.joinpath("conftest.py").read_text(encoding="utf-8"))
    pytester.makeini("[pytest]\nmarkers =\n    acl: group\n")
    pytester.makepyfile(
        """
        import pytest

        @pytest.fixture
        def cleared_flag(monkeypatch):
            monkeypatch.delenv("HARBORRAG_ACL_STRICT", raising=False)

        @pytest.mark.acl
        def test_needs_a_server():
            pytest.skip("no server")

        @pytest.mark.acl
        def test_skips_after_the_flag_is_cleared(cleared_flag):
            pytest.skip("no server")

        def test_plain_skip():
            pytest.skip("plain")
        """
    )

    monkeypatch.delenv("HARBORRAG_ACL_STRICT", raising=False)
    relaxed = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")
    strict = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    strict.assert_outcomes(failed=2, skipped=1)
    relaxed.assert_outcomes(skipped=3)


def test_acl_gates_job_runs_the_acl_group_with_strict_skips() -> None:
    """Kills the mutants that drop ``-n 0``, strict mode or one of the three stores.

    Without the FalkorDB service and its URL, the live graph-label test fails under CI.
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


def _test_tree_files(*patterns: str) -> list[Path]:
    """Return the files under the package and root test trees that match ``patterns``."""
    roots = [*ROOT.glob("packages/*/tests"), ROOT / "tests"]
    return sorted({path for root in roots for pattern in patterns for path in root.rglob(pattern)})


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _is_fixture(decorator: ast.expr) -> bool:
    """Whether ``decorator`` is ``pytest.fixture`` or ``pytest_asyncio.fixture``, called or not."""
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return isinstance(target, ast.Attribute) and target.attr == "fixture"


def _requested_fixtures(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Return the fixtures ``function`` takes as parameters or asks for by name."""
    arguments = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    return {argument.arg for argument in arguments} | _named_requests(function)


def _named_requests(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    return {
        argument.value
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _FIXTURE_CALLS
        for argument in node.args
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
    }


def _reads_postgres_url(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id in POSTGRES_URL_NAMES)
        or (isinstance(node, ast.Constant) and node.value in POSTGRES_URL_NAMES)
        for node in ast.walk(function)
    )


type FixtureFunction = ast.FunctionDef | ast.AsyncFunctionDef


def _local_dependencies(
    fixture: FixtureFunction, functions: dict[str, FixtureFunction]
) -> Iterator[FixtureFunction]:
    """Walk calls to helpers defined in the same conftest, once per function."""
    pending = [fixture]
    seen: set[str] = set()
    while pending:
        function = pending.pop()
        if function.name in seen:
            continue
        seen.add(function.name)
        yield function
        pending.extend(
            functions[call.func.id]
            for call in ast.walk(function)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id in functions
        )


def _fixture_dependencies(path: Path) -> Iterator[tuple[str, set[str], bool]]:
    """Yield each fixture's requests and whether it or a local helper reads the URL."""
    functions = {
        node.name: node
        for node in _parse(path).body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    for fixture in functions.values():
        if not any(map(_is_fixture, fixture.decorator_list)):
            continue
        dependencies = list(_local_dependencies(fixture, functions))
        needs = _requested_fixtures(fixture)
        for helper in dependencies[1:]:
            needs.update(_named_requests(helper))
        yield fixture.name, needs, any(map(_reads_postgres_url, dependencies))


def _postgres_fixtures(test_path: Path | None = None) -> frozenset[str]:
    """Derive, from the conftests, the fixtures that reach the test PostgreSQL.

    Args:
        test_path: A test file, to read only the conftests pytest gives it, which are those
            in its own and its parent directories. ``None`` reads every conftest.
    """
    requested: dict[str, set[str]] = {}
    reached: set[str] = set()
    for path in [ROOT / "conftest.py", *_test_tree_files("conftest.py")]:
        if test_path is not None and not test_path.is_relative_to(path.parent):
            continue
        for name, needs, reads_url in _fixture_dependencies(path):
            requested.setdefault(name, set()).update(needs)
            if reads_url:
                reached.add(name)
    while grown := {name for name, needs in requested.items() if needs & reached} - reached:
        reached |= grown
    return frozenset(reached)


def _test_modules(fixtures: frozenset[str]) -> Iterator[tuple[Path, ast.Module]]:
    """Yield each test module that names one of ``fixtures``, parsed."""
    for path in _test_tree_files(*TEST_FILE_PATTERNS):
        source = path.read_text(encoding="utf-8")
        if any(name in source for name in fixtures):
            yield path, ast.parse(source, filename=str(path))


def _uses_postgres(tree: ast.Module, fixtures: frozenset[str]) -> bool:
    """Whether a function in ``tree`` takes or asks for one of ``fixtures``."""
    return any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and _requested_fixtures(node) & fixtures
        for node in ast.walk(tree)
    )


def _is_acl_mark(node: ast.expr) -> bool:
    """Whether ``node`` is ``pytest.mark.acl`` itself; one inside ``pytest.param`` does not count."""
    target = node.func if isinstance(node, ast.Call) else node
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "acl"
        and isinstance(target.value, ast.Attribute)
        and target.value.attr == "mark"
    )


def _pytestmark_has_acl(body: list[ast.stmt]) -> bool:
    """Whether the last ``pytestmark`` assigned in ``body`` includes the ``acl`` mark."""
    value: ast.expr | None = None
    for statement in body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "pytestmark"
            for target in statement.targets
        ):
            value = statement.value
        elif (
            isinstance(statement, ast.AnnAssign)
            and isinstance(statement.target, ast.Name)
            and statement.target.id == "pytestmark"
        ):
            value = statement.value
    marks = value.elts if isinstance(value, ast.List | ast.Tuple) else [value] if value else []
    return any(map(_is_acl_mark, marks))


def _tests_outside_acl(body: list[ast.stmt], *, marked: bool = False) -> list[str]:
    """Return the tests in ``body`` with no ``acl`` mark from module, class or decorator."""
    marked = marked or _pytestmark_has_acl(body)
    outside: list[str] = []
    for statement in body:
        if isinstance(statement, ast.ClassDef):
            class_marked = marked or any(map(_is_acl_mark, statement.decorator_list))
            outside += _tests_outside_acl(statement.body, marked=class_marked)
        elif (
            isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef)
            and statement.name.startswith("test")
            and not marked
            and not any(map(_is_acl_mark, statement.decorator_list))
        ):
            outside.append(statement.name)
    return outside


def test_postgres_fixtures_are_derived_from_the_conftests() -> None:
    """Kills the mutant where the walk stops at the fixture that reads the URL."""
    assert _postgres_fixtures() >= KNOWN_POSTGRES_FIXTURES


def test_every_module_using_the_acl_postgres_fixtures_is_in_the_acl_group() -> None:
    """A PostgreSQL test without the ``acl`` mark is missing from the ACL group.

    ``acl-gates`` selects ``-m acl``, so such a test never runs under strict mode;
    ``test-integration`` runs it only as ``integration and not acl``. Kills the
    mutant: ``pytest.mark.acl`` removed from the ``pytestmark`` of one PostgreSQL module.
    """
    using = [
        (path, tree)
        for path, tree in _test_modules(_postgres_fixtures())
        if _uses_postgres(tree, _postgres_fixtures(path))
    ]
    outside = {
        path.relative_to(ROOT).as_posix(): tests
        for path, tree in using
        if (tests := _tests_outside_acl(tree.body))
    }

    assert {path.name for path, _tree in using} >= KNOWN_POSTGRES_MODULES
    assert outside == {}


def _import_time_calls(node: ast.AST) -> Iterator[ast.Call]:
    """Yield the calls under ``node`` that run on import, skipping function bodies."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        if isinstance(child, ast.Call):
            yield child
        yield from _import_time_calls(child)


def _is_import_time_skip(call: ast.Call) -> bool:
    """Whether ``call`` is ``pytest.skip`` or ``pytest.importorskip``, not a ``pytest.mark.skip``."""
    if isinstance(call.func, ast.Name):
        return call.func.id in _IMPORT_TIME_SKIPS
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr in _IMPORT_TIME_SKIPS
        and not (isinstance(call.func.value, ast.Attribute) and call.func.value.attr == "mark")
    )


def test_no_acl_module_or_its_conftests_skip_on_import() -> None:
    """Strict mode never sees a skip raised while a module or conftest is imported.

    That skip is a collection report, not a test report, so it would drop the module's
    tests and stay green. Kills the mutant: ``pytest.importorskip("asyncpg")`` at the
    top of an acl module.
    """
    modules = [
        path
        for path in _test_tree_files(*TEST_FILE_PATTERNS)
        if "mark.acl" in path.read_text(encoding="utf-8")
    ]
    conftests = {
        parent / "conftest.py"
        for path in modules
        for parent in path.parents
        if parent.is_relative_to(ROOT)
    }
    checked = [*modules, *(path for path in conftests if path.is_file())]
    skipping = sorted(
        path.relative_to(ROOT).as_posix()
        for path in checked
        if any(map(_is_import_time_skip, _import_time_calls(_parse(path))))
    )

    assert {path.name for path in modules} >= KNOWN_POSTGRES_MODULES
    assert skipping == []


@pytest.mark.parametrize(
    ("module", "fixture"),
    [
        ("tests/acl/test_http_mcp_parity.py", "shared_world"),
        ("tests/acl/test_http_mcp_parity.py", "shared_world_services"),
        ("packages/harborrag-runtime/tests/acl/test_canary_reset_access.py", "shared_live_world"),
    ],
)
def test_module_scoped_postgres_world_is_checked(module: str, fixture: str) -> None:
    """Helper calls inside fixtures must not conceal a PostgreSQL dependency."""
    assert fixture in _postgres_fixtures(ROOT / module)
