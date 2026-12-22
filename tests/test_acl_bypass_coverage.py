"""Every access-control bypass attempt is mapped to tests that exist and run in ``acl-gates``.

``BYPASS_TESTS`` lists each bypass attempt the requirements name with the tests that prove
it closed. These checks read the test files' syntax, so they also see the tests that only
the ``acl-gates`` job runs.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pytest

from harborrag_core.testing.acl_bypass import BYPASS_TESTS

from .acl_marks import body_marks_acl, names_acl_mark

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ROOT = Path(__file__).resolve().parents[1]
ROWS_FILE = "packages/harborrag-core/src/harborrag_core/testing/acl_bypass.py"
STORY_BYPASSES: dict[str, tuple[str, ...]] = {
    "release gates": (
        "Caller names another tenant",
        "Caller names an ungranted project or source",
        "Read by ID outside the grants",
        "Graph search",
        "Another caller's cached answer",
        "PostgreSQL unavailable",
        "Stale data in Qdrant",
        "Grant revoked between two requests",
        "Restricted text in logs or traces",
        "Identity in a request field or tool argument",
        "User filter tries to widen",
        "Adapter call without a filter",
    ),
    "HTTP leak matrix in CI": (
        "Forged tenant in a query parameter",
        "Forged tenant in `X-Tenant-Id`",
        "Narrowing to an ungranted project or source",
        "Another tenant's project",
        "Another tenant's document",
        "Read by ID outside the grants",
        "Identity in a request field",
        "Closed routes",
        "Reader key on an admin route",
        "Bad, expired or revoked key",
        "Object-storage URLs",
        "Permission store down",
        "Another caller's cached answer",
        "End to end over HTTP, on every PR",
    ),
    "MCP parity": (
        "Forged tenant or group IDs in tool arguments",
        "Migrated all-tenants key",
        "Invalid, expired or revoked keys",
        "Permission store down",
    ),
}
"""Each story's bypass attempts, as the requirement lists them, one row each."""
MAPPED_TESTS = sorted({test for row in BYPASS_TESTS for test in row.tests})
"""Every node ID the rows name, once each."""
NESTED_SAMPLE = """
import pytest


class TestGrouped:
    pytestmark = pytest.mark.acl

    def test_inside(self) -> None: ...


def helper() -> None:
    def test_nested() -> None: ...
"""
"""A module whose only test is a method, beside a test-like name nested in a helper."""
DUPLICATED_SAMPLE = """
import pytest

pytestmark = pytest.mark.acl


def test_twice() -> None: ...


def test_twice() -> None: ...


class TestTwice:
    def test_inside(self) -> None: ...


class TestTwice:
    def test_inside(self) -> None: ...
"""
"""A module that defines a test and a class twice, so the later one shadows the first."""

type Definition = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class Located:
    """A mapped test found in its parsed file.

    Attributes:
        module: The parsed test file.
        classes: The classes around the test, outermost first; empty for a module function.
        test: The test function itself.
    """

    module: ast.Module
    classes: tuple[ast.ClassDef, ...]
    test: Definition


def _well_formed(node_id: str) -> bool:
    """Tell whether a node ID names a test file under the root and an unparametrized test."""
    path_text, *names = node_id.split("::")
    path = PurePosixPath(path_text)
    return (
        "[" not in node_id
        and not path.is_absolute()
        and ".." not in path.parts
        and path.name.startswith("test_")
        and path.suffix == ".py"
        and bool(names)
        and names[-1].startswith("test_")
        and all(name.startswith("Test") for name in names[:-1])
    )


@functools.cache
def _parsed(path_text: str) -> ast.Module | None:
    """Parse a repository-relative file, or return None when there is no such file."""
    path = ROOT / path_text
    if not path.is_file():
        return None
    return ast.parse(path.read_text(encoding="utf-8"), filename=path_text)


def _definition(body: Sequence[ast.stmt], name: str) -> ast.stmt | None:
    """Return the one class or function ``body`` defines as ``name``, or None without one.

    A name defined twice fails the check: pytest collects only the later definition, so
    a row could point at code that never runs.
    """
    found = [
        statement
        for statement in body
        if isinstance(statement, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and statement.name == name
    ]
    if len(found) > 1:
        pytest.fail(f"{name} is defined {len(found)} times in one body; {ROWS_FILE}")
    return found[0] if found else None


def _resolve(module: ast.Module, names: Sequence[str]) -> Located | None:
    """Find ``Class::...::test`` among the module's top-level statements, class by class."""
    *class_names, test_name = names
    body: Sequence[ast.stmt] = module.body
    classes: list[ast.ClassDef] = []
    for class_name in class_names:
        found = _definition(body, class_name)
        if not isinstance(found, ast.ClassDef):
            return None
        classes.append(found)
        body = found.body
    test = _definition(body, test_name)
    if not isinstance(test, ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    return Located(module, tuple(classes), test)


def _locate(node_id: str) -> Located | None:
    """Find the test a node ID names, or None when the ID is malformed or stale."""
    if not _well_formed(node_id):
        return None
    path_text, *names = node_id.split("::")
    module = _parsed(path_text)
    return None if module is None else _resolve(module, names)


def _decorated_acl(definition: ast.ClassDef | Definition) -> bool:
    """Tell whether one of the definition's decorators names ``acl``."""
    return any(names_acl_mark(decorator) for decorator in definition.decorator_list)


def _in_acl_group(located: Located) -> bool:
    """Tell whether the module, a class around the test or the test itself carries ``acl``."""
    return (
        body_marks_acl(located.module.body)
        or any(body_marks_acl(cls.body) or _decorated_acl(cls) for cls in located.classes)
        or _decorated_acl(located.test)
    )


@pytest.mark.parametrize("story", list(STORY_BYPASSES))
def test_every_story_bypass_row_is_mapped(story: str) -> None:
    """Each story's rows are exactly the bypass attempts it lists, one row each.

    Mutants killed: a row dropped from ``BYPASS_TESTS``; a row repeated, which would let a
    second copy hide a stale one; a row filed under another story.
    """
    mapped = sorted(row.bypass for row in BYPASS_TESTS if row.story == story)

    assert mapped == sorted(STORY_BYPASSES[story]), f"rows of {story!r} in {ROWS_FILE}"


def test_every_row_names_a_known_story() -> None:
    """Every row is filed under one of the stories the requirements list.

    Mutant killed: an extra row under a story no literal list holds, which every
    per-story comparison leaves out.
    """
    assert {row.story for row in BYPASS_TESTS} == set(STORY_BYPASSES), ROWS_FILE


def test_no_row_is_left_to_reconcile() -> None:
    """Every row names at least one test.

    Mutant killed: a row whose tests are left empty, to fill in later.
    """
    assert [row.bypass for row in BYPASS_TESTS if not row.tests] == [], ROWS_FILE


@pytest.mark.parametrize("node_id", MAPPED_TESTS)
def test_every_mapped_test_exists(node_id: str) -> None:
    """The node ID names a test file under the root and a test pytest collects there.

    Mutants killed: a mapped test renamed, moved or deleted while its row stays; a
    ``[param]`` suffix, which maps one case and goes stale when the case is renamed; a name
    that exists only nested inside a helper, where pytest never collects it.
    """
    assert _locate(node_id) is not None, f"no such test; update its row in {ROWS_FILE}"


@pytest.mark.parametrize("node_id", MAPPED_TESTS)
def test_every_mapped_test_is_in_the_acl_group(node_id: str) -> None:
    """The mapped test carries ``acl``, so ``acl-gates`` runs it with strict skips.

    Mutant killed: ``pytest.mark.acl`` dropped from a mapped module's ``pytestmark``. Its
    integration tests then run in no CI job, and a missing backend skips the rest unseen.
    """
    located = _locate(node_id)

    assert located is not None, f"no such test; update its row in {ROWS_FILE}"
    assert _in_acl_group(located), f"{node_id} carries no acl mark"


def test_a_method_resolves_inside_its_class_and_a_nested_name_never_does() -> None:
    """``Class::test`` reaches a method and its class's ``acl``, and nothing else does.

    No mapped test is a method today, so this pins the class path. Mutants killed: a scan of
    the whole tree, which finds the method without its class and a test-like name nested in
    a helper; the class's own ``pytestmark`` ignored.
    """
    module = ast.parse(NESTED_SAMPLE)

    method = _resolve(module, ["TestGrouped", "test_inside"])

    assert method is not None
    assert _in_acl_group(method)
    assert _resolve(module, ["test_inside"]) is None
    assert _resolve(module, ["test_nested"]) is None
    assert _resolve(module, ["helper", "test_nested"]) is None


@pytest.mark.parametrize(
    "names", [["test_twice"], ["TestTwice", "test_inside"]], ids=["function", "class"]
)
def test_a_name_defined_twice_in_one_body_fails(names: list[str]) -> None:
    """A test or class defined twice fails the lookup, since pytest runs only the later one.

    Mutant killed: the lookup takes the first definition, which the later one shadows, so a
    row can point at code pytest never runs.
    """
    module = ast.parse(DUPLICATED_SAMPLE)

    with pytest.raises(pytest.fail.Exception, match="defined 2 times"):
        _resolve(module, names)
