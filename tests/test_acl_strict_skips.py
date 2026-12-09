"""The strict-skip hook in the root conftest and the ``acl-gates`` job that turns it on."""

from __future__ import annotations

import ast
import importlib.util
import re
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.acl]
pytest_plugins = ["pytester"]

ROOT = Path(__file__).resolve().parents[1]
TEST_WORKFLOW = ROOT / ".github/workflows/test.yml"
ACL_FAILURE_CONDITION = re.compile(r'needs\.acl-gates\.result\s*}}"\s*!=\s*"success"')
ACL_OVERALL_STATUS = re.compile(r"needs\.acl-gates\.result\s*==\s*'success'")
SKIP_REASON = "no PostgreSQL configured"
POSTGRES_FIXTURES = frozenset(
    {
        "acl_login_url",
        "acl_postgres_admin_url",
        "acl_postgres_template",
        "acl_postgres_url",
        "empty_database_url",
        "permission_world",
        "search_login_url",
        "world_backend",
    }
)
"""Fixtures of the ACL conftest that reach the test PostgreSQL, directly or by parameter."""
KNOWN_POSTGRES_MODULES = frozenset(
    {"test_access_roles_postgres.py", "test_permission_reader_contract.py"}
)
"""Modules the scan must find, so a wrong root cannot pass with nothing scanned."""
_FIXTURE_CALLS = frozenset({"usefixtures", "getfixturevalue"})


def _root_conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location("harborrag_root_conftest", ROOT / "conftest.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    """Kills the mutant where the hook is defined but never registered with pytest."""
    pytester.makeconftest(ROOT.joinpath("conftest.py").read_text(encoding="utf-8"))
    pytester.makeini("[pytest]\nmarkers =\n    acl: group\n")
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.acl
        def test_needs_a_server():
            pytest.skip("no server")

        def test_plain_skip():
            pytest.skip("plain")
        """
    )

    monkeypatch.delenv("HARBORRAG_ACL_STRICT", raising=False)
    relaxed = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")
    strict = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    strict.assert_outcomes(failed=1, skipped=1)
    relaxed.assert_outcomes(skipped=2)


def test_acl_gates_job_runs_the_acl_group_with_strict_skips() -> None:
    """Kills the mutants that drop the job from ``test-summary`` or drop a store from it.

    Without the FalkorDB service and its URL, the live graph-label test fails under CI.
    """
    workflow = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["acl-gates"]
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


def test_test_summary_fails_when_the_acl_gates_job_fails() -> None:
    """Kills the mutants that leave ``acl-gates`` out of the failure condition or status.

    An ``echo`` of the job result is not enough: the ``if`` comparison and
    ``overall_status`` must each test it.
    """
    summary = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["test-summary"]
    check, status = (step["run"] for step in summary["steps"][:2])

    assert "acl-gates" in summary["needs"]
    assert ACL_FAILURE_CONDITION.search(check)
    assert ACL_OVERALL_STATUS.search(status)


def _test_modules() -> Iterator[tuple[Path, ast.Module]]:
    """Yield each package and root test module that names a PostgreSQL fixture, parsed."""
    paths = [*ROOT.glob("packages/*/tests/**/test_*.py"), *ROOT.glob("tests/**/test_*.py")]
    for path in sorted(paths):
        source = path.read_text(encoding="utf-8")
        if any(name in source for name in POSTGRES_FIXTURES):
            yield path, ast.parse(source, filename=str(path))


def _uses_postgres(tree: ast.Module) -> bool:
    """Whether a function takes a PostgreSQL fixture, or a mark or call names one."""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            if {argument.arg for argument in arguments} & POSTGRES_FIXTURES:
                return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _FIXTURE_CALLS
            and any(
                isinstance(argument, ast.Constant) and argument.value in POSTGRES_FIXTURES
                for argument in node.args
            )
        ):
            return True
    return False


def _names_acl_mark(node: ast.AST) -> bool:
    """Whether ``node`` contains ``pytest.mark.acl``."""
    return any(
        isinstance(child, ast.Attribute)
        and child.attr == "acl"
        and isinstance(child.value, ast.Attribute)
        and child.value.attr == "mark"
        for child in ast.walk(node)
    )


def _tests_outside_acl(tree: ast.Module) -> list[str]:
    """Return the tests that carry no ``acl`` mark, from the module or their decorators."""
    module_marked = any(
        isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "pytestmark"
            for target in statement.targets
        )
        and _names_acl_mark(statement.value)
        for statement in tree.body
    )
    if module_marked:
        return []
    return [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test")
        and not any(_names_acl_mark(decorator) for decorator in node.decorator_list)
    ]


def test_every_module_using_the_acl_postgres_fixtures_is_in_the_acl_group() -> None:
    """A PostgreSQL test without the ``acl`` mark would run in no CI job.

    ``acl-gates`` selects ``-m acl`` and the package jobs deselect ``integration``, so
    such a test would be deselected everywhere and stay green. Kills the mutant:
    ``pytest.mark.acl`` removed from the ``pytestmark`` of one PostgreSQL module.
    """
    using = [(path, tree) for path, tree in _test_modules() if _uses_postgres(tree)]
    outside = {
        path.relative_to(ROOT).as_posix(): tests
        for path, tree in using
        if (tests := _tests_outside_acl(tree))
    }

    assert {path.name for path, _tree in using} >= KNOWN_POSTGRES_MODULES
    assert outside == {}
