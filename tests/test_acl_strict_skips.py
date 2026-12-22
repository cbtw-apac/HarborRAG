"""The strict ACL hooks in the root conftest and the scans that keep ``acl`` tests in their reach."""

from __future__ import annotations

import ast
import functools
import importlib.util
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace

import pytest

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
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
"""``python_files`` in pyproject.toml."""
KNOWN_ACL_MODULES = frozenset(
    {"test_acl_side_routes.py", "test_http_leak_matrix.py", "test_acl_strict_skips.py"}
)
"""Modules with ``acl`` tests the scans must find, so a wrong root cannot pass with nothing scanned."""
SKIP_MARKS = frozenset({"skip", "skipif"})
SKIP_CALLS = frozenset({"importorskip", "skip"})
MODULE_WIDE = "<module>"
"""How the skip-mark scan names a module whose ``pytestmark`` holds ``acl``."""
LAYERS_BUT_CHAOS = ("unit", "contract", "integration", "graybox", "e2e")
LAYERS_SETTING = "HARBORRAG_ACL_REQUIRED_LAYERS"
MARKS_SAMPLE = """
import pytest


@pytest.mark.acl
class TestGrouped:
    def test_by_class(self) -> None: ...


class TestOwnMark:
    pytestmark = pytest.mark.acl

    def test_by_class_body(self) -> None: ...


class TestLastMark:
    pytestmark = pytest.mark.acl
    pytestmark: pytest.MarkDecorator = pytest.mark.unit

    def test_by_last_value(self) -> None: ...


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
SKIP_REASON = "no PostgreSQL configured"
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
    return SimpleNamespace(
        getoption=lambda name, default=None: options.get(name, default), stash=pytest.Stash()
    )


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
        if (tests := tests_outside_acl(tree))
    }

    assert {path.name for path, _tree in using} >= KNOWN_POSTGRES_MODULES
    assert outside == {}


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


@functools.cache
def _acl_modules() -> tuple[tuple[str, ast.Module], ...]:
    """Return every test module holding ``pytest.mark.acl`` anywhere, parsed, by its path."""
    parsed = (
        (path.relative_to(ROOT).as_posix(), _parse(path))
        for path in _test_tree_files(*TEST_FILE_PATTERNS)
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
    """Whether ``node`` calls ``pytest.skip`` or ``pytest.importorskip``, not ``pytest.mark.skip``."""
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        return node.func.id in SKIP_CALLS
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in SKIP_CALLS
        and not (isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "mark")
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
    marked through its class counts as outside ``acl``; a replaced ``pytestmark`` still read,
    or an annotated one missed; a ``pytest.param`` mark read as marking the whole test, so
    its other cases count as ``acl``; a test-like name nested in a helper, which pytest
    never collects, counted as a test.
    """
    tree = ast.parse(MARKS_SAMPLE)

    tests = {test.name: test for test in marked_tests(tree)}

    assert list(tests) == [
        "TestGrouped::test_by_class",
        "TestOwnMark::test_by_class_body",
        "TestLastMark::test_by_last_value",
        "test_one_case",
        "test_plain",
    ]
    assert tests_outside_acl(tree) == [
        "TestLastMark::test_by_last_value",
        "test_one_case",
        "test_plain",
    ]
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


def test_no_acl_module_or_its_conftests_skip_on_import() -> None:
    """No module holding an ``acl`` test, nor a conftest above it, skips while pytest imports it.

    That skip is a collection report, not a test report, so it drops the module's tests
    before the strict hook sees one, and ``acl-gates`` stays green with the tests gone. Kills
    the mutant: ``pytest.importorskip("asyncpg")`` at the top of an ``acl`` module. Skip
    inside a fixture or the test instead, where strict mode fails it.
    """
    modules = dict(_acl_modules())
    conftests = {
        parent / "conftest.py"
        for path in modules
        for parent in (ROOT / path).parents
        if parent.is_relative_to(ROOT)
    }
    checked = modules | {
        path.relative_to(ROOT).as_posix(): _parse(path) for path in conftests if path.is_file()
    }
    skipping = {
        path: lines for path, tree in checked.items() if (lines := _import_time_skips(tree))
    }

    assert {PurePosixPath(path).name for path in modules} >= (
        KNOWN_ACL_MODULES | KNOWN_POSTGRES_MODULES
    )
    assert skipping == {}


def test_no_acl_test_carries_a_skip_mark() -> None:
    """No ``acl`` test, class or case carries ``pytest.mark.skip`` or ``pytest.mark.skipif``.

    Strict mode fails such a test in ``acl-gates``, but the default run reports it as a
    plain skip. Kills the mutant: a skip or skipif mark on an ``acl`` test.
    """
    marked = {path: names for path, tree in _acl_modules() if (names := _acl_skip_marks(tree))}

    assert marked == {}
