"""The strict ACL hooks in the root conftest, the gates they need, and the jobs that run them."""

from __future__ import annotations

import ast
import functools
import importlib.util
import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import scripts.acl_e2e_preflight as preflight
import yaml

from .acl_marks import (
    ACL_MARK,
    all_mark_names,
    body_marks_acl,
    marked_tests,
    tests_outside_acl,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]
pytest_plugins = ["pytester"]

ROOT = Path(__file__).resolve().parents[1]
TEST_WORKFLOW = ROOT / ".github/workflows/test.yml"
MAKEFILE = ROOT / "Makefile"
TEST_MODULE_GLOBS = (
    "packages/*/tests/**/test_*.py",
    "packages/*/tests/**/*_test.py",
    "tests/**/test_*.py",
    "tests/**/*_test.py",
)
"""Every test module pytest collects, as ``python_files`` names them."""
KNOWN_ACL_MODULES = frozenset(
    {"test_acl_side_routes.py", "test_http_leak_matrix.py", "test_acl_strict_skips.py"}
)
"""Modules with ``acl`` tests the scans must find, so a wrong root cannot pass with nothing scanned."""
SKIP_MARKS = frozenset({"skip", "skipif"})
SKIP_CALLS = frozenset({"importorskip", "skip"})
MODULE_WIDE = "<module>"
"""How the skip-mark scan names a module whose ``pytestmark`` holds ``acl``."""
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
"""The fewest minutes ``acl-gates`` may have; the whole strict group runs for about 30."""
MARKS_SAMPLE = """
import pytest


@pytest.mark.acl
class TestGrouped:
    def test_by_class(self) -> None: ...


class TestOwnMark:
    pytestmark = pytest.mark.acl

    def test_by_class_body(self) -> None: ...


@pytest.mark.parametrize("case", [pytest.param(1, marks=pytest.mark.acl), 2])
def test_one_case(case: int) -> None: ...


def test_plain() -> None: ...


def helper() -> None:
    def test_nested() -> None: ...
"""
"""Tests whose ``acl`` comes from a class, a class body or one ``pytest.param`` case."""
IMPORT_SKIPS_SAMPLE = """
import pytest

fastmcp = pytest.importorskip("fastmcp")

try:
    import prefab_ui
except ImportError:
    pytest.skip("no ui", allow_module_level=True)


class TestGrouped:
    jsonschema = pytest.importorskip("jsonschema")

    def test_in_body(self) -> None:
        pytest.importorskip("botocore")


@pytest.mark.acl
def test_in_function() -> None:
    pytest.importorskip("botocore")
    pytest.skip("a skip in a body reaches the strict hook")
"""
"""Skips on lines 4, 9 and 13 run at import; those on lines 16, 21 and 22 run in a test."""
SKIP_MARKS_SAMPLE = """
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.skip(reason="not acl")
def test_skipped_plain() -> None: ...


@pytest.mark.acl
@pytest.mark.skipif(True, reason="acl")
def test_skipped_acl() -> None: ...


@pytest.mark.acl
class TestGrouped:
    @pytest.mark.skip(reason="acl through its class")
    def test_method(self) -> None: ...


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(1, marks=[pytest.mark.acl, pytest.mark.skip]),
        pytest.param(2, marks=pytest.mark.skip),
    ],
)
def test_cases(case: int) -> None: ...


@pytest.mark.parametrize("case", [pytest.param(1, marks=pytest.mark.acl)])
@pytest.mark.skipif(True, reason="every case")
def test_every_case_skipped(case: int) -> None: ...
"""
"""A skipped test outside ``acl`` beside skipped ``acl`` tests, classes and cases."""
WHOLLY_ACL_SAMPLE = """
import pytest

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.fixture(params=[pytest.param("embedded", marks=pytest.mark.skip)])
def world(request: pytest.FixtureRequest) -> str:
    return request.param


def test_world(world: str) -> None: ...
"""
"""An ``acl`` module whose only skip mark sits on a fixture parameter."""
LAYER_SAMPLE = """
import pytest

pytestmark = pytest.mark.acl


@pytest.mark.unit
def test_unit() -> None: ...


@pytest.mark.contract
def test_contract() -> None: ...


@pytest.mark.integration
def test_integration() -> None: ...


@pytest.mark.graybox
def test_graybox() -> None: ...


@pytest.mark.e2e
def test_e2e() -> None: ...
"""
"""One ``acl`` test of every required layer but ``chaos``."""
CHAOS_SAMPLE = """
import pytest


@pytest.mark.acl
@pytest.mark.chaos
def test_chaos() -> None: ...
"""
"""The ``chaos`` test that completes the layers."""
LAYER_INI = """[pytest]
addopts = -m "not integration and not e2e"
markers =
    acl: group
    unit: layer
    contract: layer
    integration: layer
    graybox: layer
    chaos: layer
    e2e: layer
"""
"""Registers the layers, and deselects two of them in ``addopts`` as the repository does."""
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


def _layered_item(layer: str) -> SimpleNamespace:
    marks = {ACL_MARK, layer}
    return SimpleNamespace(get_closest_marker=lambda name: object() if name in marks else None)


def _config(markexpr: str, *, numprocesses: int | None = None) -> SimpleNamespace:
    options: dict[str, object] = {"markexpr": markexpr, "numprocesses": numprocesses}
    return SimpleNamespace(getoption=lambda name, default=None: options.get(name, default))


def _session(config: SimpleNamespace, layers: tuple[str, ...]) -> SimpleNamespace:
    return SimpleNamespace(config=config, items=[_layered_item(layer) for layer in layers])


@pytest.fixture(autouse=True)
def _every_layer_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the layer setting, which a CI shard exports for every test it runs."""
    monkeypatch.delenv(LAYERS_SETTING, raising=False)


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


def test_missing_layer_fails_a_strict_acl_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """A strict ``-m acl`` run that selects no ``chaos`` test is a usage error naming it.

    Kills the mutants: the collection hook ignoring layers, so a deleted or deselected layer
    passes silently; a hook that refuses every strict run, even one holding every layer.
    """
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")
    conftest = _root_conftest()
    partial = _session(_config("acl"), LAYERS_BUT_CHAOS)
    whole = _session(_config("acl"), conftest.ACL_REQUIRED_LAYERS)

    assert conftest.missing_acl_layers(partial.items) == ("chaos",)
    with pytest.raises(pytest.UsageError, match=r"layers: chaos$"):
        conftest.pytest_collection_finish(partial)
    assert conftest.missing_acl_layers(whole.items) == ()
    conftest.pytest_collection_finish(whole)


@pytest.mark.parametrize(
    ("value", "layers"),
    [
        (None, ("unit", "contract", "integration", "graybox", "chaos", "e2e")),
        ("unit,contract", ("unit", "contract")),
        (" e2e , unit ", ("unit", "e2e")),
    ],
    ids=["unset", "two", "spaced-and-reordered"],
)
def test_layer_setting_names_the_required_layers(
    value: str | None, layers: tuple[str, ...]
) -> None:
    """``HARBORRAG_ACL_REQUIRED_LAYERS`` names the layers; unset, it names all six.

    Kills the mutants: the setting ignored; spaces around a name kept, so a spaced list
    names an unknown layer.
    """
    environ = {} if value is None else {LAYERS_SETTING: value}

    assert _root_conftest().required_acl_layers(environ) == layers


@pytest.mark.parametrize("value", ["", " ", "unit,,e2e", "unit,", "bogus", "Unit"])
def test_a_bad_layer_setting_stops_a_strict_acl_run(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty value, an empty name or an unknown layer is a usage error naming both.

    The check runs before collection, so a bad value fails at once. Kills the mutants: an
    empty value or name taken as no layer required, which passes every run; unknown names
    dropped instead of refused; the setting checked only after the whole group is collected.
    """
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")
    monkeypatch.setenv(LAYERS_SETTING, value)

    with pytest.raises(pytest.UsageError) as refusal:
        _root_conftest().pytest_configure(_config("acl", numprocesses=0))

    assert str(refusal.value).startswith(f"{LAYERS_SETTING} must be a comma-separated list")
    assert str(refusal.value).endswith(f"; it is {value!r}")


def test_layer_check_requires_only_the_named_layers(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the layer setting, a strict run must hold only the layers it names.

    Kills the mutant where the collection hook requires every layer whatever the setting
    names, which fails each CI shard.
    """
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")
    conftest = _root_conftest()
    without_chaos = _session(_config("acl"), LAYERS_BUT_CHAOS)

    monkeypatch.setenv(LAYERS_SETTING, ",".join(LAYERS_BUT_CHAOS))
    conftest.pytest_collection_finish(without_chaos)
    monkeypatch.setenv(LAYERS_SETTING, "chaos,unit")
    with pytest.raises(pytest.UsageError, match=r"layers: chaos$"):
        conftest.pytest_collection_finish(without_chaos)


@pytest.mark.parametrize(
    ("strict", "markexpr"),
    [("1", "acl and unit"), ("1", "not acl"), ("0", "acl"), (None, "acl")],
    ids=["narrowed", "negated", "relaxed", "unset"],
)
def test_layer_check_ignores_runs_that_are_not_the_acl_group(
    strict: str | None, markexpr: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the whole group, ``-m acl`` exactly under strict mode, must hold every layer.

    Kills the mutants: the hook matching any marker expression that names ``acl``; the hook
    firing outside strict mode.
    """
    if strict is None:
        monkeypatch.delenv("HARBORRAG_ACL_STRICT", raising=False)
    else:
        monkeypatch.setenv("HARBORRAG_ACL_STRICT", strict)

    _root_conftest().pytest_collection_finish(_session(_config(markexpr), ("unit",)))


def test_layer_check_leaves_xdist_workers_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker sees only the tests xdist hands it, so the check runs only where pytest collects.

    Kills the mutant where the hook also runs on a worker, which raises inside xdist and
    ends the run with an internal error.
    """
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")
    config = _config("acl")
    config.workerinput = {"workerid": "gw0"}

    _root_conftest().pytest_collection_finish(_session(config, ("unit",)))


@pytest.mark.parametrize("numprocesses", [2, 8])
def test_strict_acl_group_refuses_xdist_workers(
    numprocesses: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A strict ``-m acl`` run on xdist workers is a usage error that asks for ``-n 0``.

    Kills the mutant without the guard: workers skip the layer check and the xdist
    controller collects nothing, so the run passes unchecked, while the PostgreSQL fixtures
    create server-wide roles side by side.
    """
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")

    with pytest.raises(pytest.UsageError, match="-n 0"):
        _root_conftest().pytest_configure(_config("acl", numprocesses=numprocesses))


@pytest.mark.parametrize(
    ("strict", "markexpr", "numprocesses"),
    [("1", "acl", 0), ("1", "acl", None), ("1", "acl and unit", 8), (None, "acl", 8)],
    ids=["serial", "without-xdist", "narrowed", "relaxed"],
)
def test_xdist_guard_leaves_other_runs_alone(
    strict: str | None,
    markexpr: str,
    numprocesses: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A serial run, one without xdist, and any run that is not the strict group go ahead.

    Kills the mutants: the guard refusing ``-n 0`` or a run with xdist disabled; the guard
    refusing the default parallel run of a narrowed or relaxed selection.
    """
    if strict is None:
        monkeypatch.delenv("HARBORRAG_ACL_STRICT", raising=False)
    else:
        monkeypatch.setenv("HARBORRAG_ACL_STRICT", strict)

    _root_conftest().pytest_configure(_config(markexpr, numprocesses=numprocesses))


def test_strict_acl_group_hooks_run_in_a_real_session(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real strict ``-m acl`` run fails on a missing layer and refuses ``-n 2``.

    A run whose layer setting leaves out the missing layer passes. Kills the mutants: either
    hook defined but never registered with pytest, so ``-n 2`` passes with no layer checked;
    the hook reading the ``-m`` of ``addopts`` instead of the last one given; the layer
    setting never reaching the hook in a real run.
    """
    pytester.makeconftest(ROOT.joinpath("conftest.py").read_text(encoding="utf-8"))
    pytester.makeini(LAYER_INI)
    pytester.makepyfile(test_layers=LAYER_SAMPLE)
    monkeypatch.setenv("HARBORRAG_ACL_STRICT", "1")

    missing = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-m", "acl", "-n", "0")
    distributed = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-m", "acl", "-n", "2")
    monkeypatch.setenv(LAYERS_SETTING, "unit, e2e")
    named = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-m", "acl", "-n", "0")
    monkeypatch.delenv(LAYERS_SETTING)
    pytester.makepyfile(test_chaos=CHAOS_SAMPLE)
    whole = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-m", "acl", "-n", "0")

    assert missing.ret == pytest.ExitCode.USAGE_ERROR
    assert "layers: chaos" in missing.stderr.str()
    assert distributed.ret == pytest.ExitCode.USAGE_ERROR
    assert "-n 0" in distributed.stderr.str()
    named.assert_outcomes(passed=5)
    whole.assert_outcomes(passed=6)


def test_acl_gates_job_runs_the_acl_group_with_strict_skips() -> None:
    """Kills the mutants that drop the job from ``test-summary`` or drop a store from it.

    Without the FalkorDB service and its URL, the live graph-label test fails under CI.
    Also kills the mutants that drop the Qdrant URL, which fails every live vector test
    under CI, and that cut the job's timeout below what the whole group needs.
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

    Kills the mutant that sets ``HARBORRAG_ACL_REQUIRED_LAYERS`` on the run step to a part
    of the layers that no other run makes up.
    """
    workflow = yaml.safe_load(TEST_WORKFLOW.read_text(encoding="utf-8"))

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
        if (tests := tests_outside_acl(tree))
    }

    assert {path.name for path, _tree in using} >= KNOWN_POSTGRES_MODULES
    assert outside == {}


@functools.cache
def _acl_modules() -> tuple[tuple[str, ast.Module], ...]:
    """Return every test module holding ``pytest.mark.acl`` anywhere, parsed, by its path."""
    paths = sorted({path for pattern in TEST_MODULE_GLOBS for path in ROOT.glob(pattern)})
    parsed = (
        (path.relative_to(ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
        for path in paths
    )
    return tuple((path, tree) for path, tree in parsed if ACL_MARK in all_mark_names(tree))


def _import_time_nodes(tree: ast.Module) -> Iterator[ast.AST]:
    """Yield every node that runs while the module is imported.

    That is everything but function bodies: class bodies, ``if`` and ``try`` blocks,
    decorators and argument defaults all run at import.
    """
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            pending.extend([*node.decorator_list, *node.args.defaults])
            pending.extend(default for default in node.args.kw_defaults if default is not None)
        elif not isinstance(node, ast.Lambda):
            pending.extend(ast.iter_child_nodes(node))


def _is_skip_call(node: ast.AST) -> bool:
    """Tell whether ``node`` calls ``pytest.importorskip`` or ``pytest.skip``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in SKIP_CALLS
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pytest"
    )


def _import_time_skips(tree: ast.Module) -> list[int]:
    """Return the lines where the module may skip itself while pytest imports it."""
    return sorted(node.lineno for node in _import_time_nodes(tree) if _is_skip_call(node))


def _acl_skip_marks(tree: ast.Module) -> list[str]:
    """Return where an ``acl`` test or case carries a skip or skipif mark.

    In a module whose ``pytestmark`` holds ``acl``, every test is an ``acl`` test, so any
    skip mark in it counts, a fixture parameter's included, and the module is named.
    Elsewhere each test and ``pytest.param`` case is checked on its own.
    """
    if body_marks_acl(tree.body):
        return [MODULE_WIDE] if all_mark_names(tree) & SKIP_MARKS else []
    return [
        test.name
        for test in marked_tests(tree)
        if any(ACL_MARK in case and case & SKIP_MARKS for case in test.cases())
    ]


def test_marks_reach_methods_through_their_class_and_one_case_through_its_param() -> None:
    """A class's mark covers its methods, and a ``pytest.param`` mark covers only its case.

    Kills the mutants: class decorators or a class ``pytestmark`` ignored, so a method
    marked through its class counts as outside ``acl``; a ``pytest.param`` mark read as
    marking the whole test, so its other cases count as ``acl``; a test-like name nested in
    a helper, which pytest never collects, counted as a test.
    """
    tree = ast.parse(MARKS_SAMPLE)

    tests = {test.name: test for test in marked_tests(tree)}

    assert list(tests) == [
        "TestGrouped::test_by_class",
        "TestOwnMark::test_by_class_body",
        "test_one_case",
        "test_plain",
    ]
    assert tests_outside_acl(tree) == ["test_one_case", "test_plain"]
    assert [ACL_MARK in case for case in tests["test_one_case"].cases()] == [False, True]


def test_import_time_skips_are_found_outside_function_bodies() -> None:
    """Skips in the module body, a ``try`` block or a class body run at import; others do not.

    Kills the mutants: a scan of the module's top-level expression statements only, which
    misses an assigned ``importorskip`` and the ones inside ``try`` or a class; a scan that
    walks into function bodies and flags the in-test skips the strict hook already fails.
    """
    assert _import_time_skips(ast.parse(IMPORT_SKIPS_SAMPLE)) == [4, 9, 13]


def test_skip_marks_count_only_on_acl_tests_and_cases() -> None:
    """A skip mark counts on an ``acl`` test, class or case, and anywhere in an ``acl`` module.

    Kills the mutants: a module-wide check, which flags a skipped test outside ``acl``
    beside ``acl`` tests; a class's ``acl`` ignored; a ``pytest.param`` case's marks
    ignored; a skip mark on a fixture parameter of an ``acl`` module missed.
    """
    assert _acl_skip_marks(ast.parse(SKIP_MARKS_SAMPLE)) == [
        "test_skipped_acl",
        "TestGrouped::test_method",
        "test_cases",
        "test_every_case_skipped",
    ]
    assert _acl_skip_marks(ast.parse(WHOLLY_ACL_SAMPLE)) == [MODULE_WIDE]


def test_no_acl_module_skips_at_import() -> None:
    """No module holding an ``acl`` test or case skips itself while pytest imports it.

    A module-level ``pytest.importorskip`` or ``pytest.skip`` drops every test of the module
    at collection, before the strict hook sees a report, so ``acl-gates`` stays green with
    the tests gone. Kills the mutant: a module-level ``pytest.importorskip`` in a module
    that holds ``acl`` tests. Skip inside the test instead, where strict mode fails it.
    """
    modules = _acl_modules()
    skipping = {path: lines for path, tree in modules if (lines := _import_time_skips(tree))}

    assert {PurePosixPath(path).name for path, _tree in modules} >= KNOWN_ACL_MODULES
    assert skipping == {}


def test_no_acl_test_carries_a_skip_mark() -> None:
    """No ``acl`` test, class or case carries ``pytest.mark.skip`` or ``pytest.mark.skipif``.

    Strict mode fails such a test in ``acl-gates``, but the default run reports it as a
    plain skip. Kills the mutant: a skip or skipif mark on an ``acl`` test.
    """
    marked = {path: names for path, tree in _acl_modules() if (names := _acl_skip_marks(tree))}

    assert marked == {}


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


def test_make_acl_e2e_resets_then_runs_the_e2e_group() -> None:
    """``make acl-e2e`` checks the stack, resets the canary tenants, then runs the suites.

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

    preflight_command, reset, suites = _recipe("acl-e2e")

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
    assert "acl-e2e" in phony.split()
    assert "make acl-e2e" in MAKEFILE.read_text(encoding="utf-8")
