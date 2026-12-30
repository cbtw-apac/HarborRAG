"""Where a parsed test module carries pytest marks, for the root gates that check ``acl`` tests.

It reads syntax trees only and never imports the module it checks. A mark on a module, a
class or a test covers every case of the test; a ``pytest.param`` mark covers only its own
case. Import it from root test modules.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

ACL_MARK = "acl"
"""The marker of the access-control release gates."""
_PYTESTMARK = "pytestmark"


@dataclass(frozen=True)
class MarkedTest:
    """A test function pytest collects, with the marks on it.

    Attributes:
        name: The test's path in its module, such as ``TestGroup::test_case``.
        marks: The marks on every case: the module's, its classes' and its own decorators'.
        case_marks: The marks each ``pytest.param`` case adds, one set per case.
    """

    name: str
    marks: frozenset[str]
    case_marks: tuple[frozenset[str], ...]

    def cases(self) -> tuple[frozenset[str], ...]:
        """Return the marks of each case: first a plain case, then each ``pytest.param``."""
        return (self.marks, *(self.marks | added for added in self.case_marks))


def _is_param(node: ast.AST) -> bool:
    """Tell whether ``node`` calls ``pytest.param``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "param"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pytest"
    )


def _outside_params(node: ast.AST) -> Iterator[ast.AST]:
    """Yield ``node`` and what it holds, leaving out each ``pytest.param`` call whole."""
    pending = [node]
    while pending:
        current = pending.pop()
        if _is_param(current):
            continue
        yield current
        pending.extend(ast.iter_child_nodes(current))


def _marks_in(nodes: Iterator[ast.AST]) -> frozenset[str]:
    """Return the names of the ``pytest.mark.<name>`` attributes among ``nodes``."""
    return frozenset(
        node.attr
        for node in nodes
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "mark"
    )


def mark_names(node: ast.AST) -> frozenset[str]:
    """Return the marks ``node`` names outside any ``pytest.param`` call."""
    return _marks_in(_outside_params(node))


def all_mark_names(node: ast.AST) -> frozenset[str]:
    """Return every mark ``node`` names, the marks of ``pytest.param`` calls included."""
    return _marks_in(ast.walk(node))


def names_acl_mark(node: ast.AST) -> bool:
    """Tell whether ``node`` names ``pytest.mark.acl`` outside any ``pytest.param`` call."""
    return ACL_MARK in mark_names(node)


def _pytestmarks(body: Sequence[ast.stmt]) -> list[ast.expr]:
    """Return the last value a module or class body assigns to ``pytestmark``, if any.

    An annotated assignment counts. An earlier value is left out, since pytest reads only
    the last one.
    """
    values: list[ast.expr] = []
    for statement in body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if statement.value is not None and any(
            isinstance(target, ast.Name) and target.id == _PYTESTMARK for target in targets
        ):
            values = [statement.value]
    return values


def body_marks_acl(body: Sequence[ast.stmt]) -> bool:
    """Tell whether a ``pytestmark`` assigned in a module or class body names ``acl``."""
    return any(names_acl_mark(value) for value in _pytestmarks(body))


def _param_marks(node: ast.AST) -> list[frozenset[str]]:
    """Return the marks of each ``pytest.param`` call in ``node``, one set per call."""
    return [
        frozenset().union(
            *(mark_names(keyword.value) for keyword in call.keywords if keyword.arg == "marks")
        )
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and _is_param(call)
    ]


def _tests_in(
    body: Sequence[ast.stmt], path: tuple[str, ...], around: Sequence[ast.expr]
) -> Iterator[MarkedTest]:
    """Yield the tests of a module or class body, with the marks of the scopes around it."""
    scope = [*around, *_pytestmarks(body)]
    for statement in body:
        if isinstance(statement, ast.ClassDef) and statement.name.startswith("Test"):
            yield from _tests_in(
                statement.body, (*path, statement.name), [*scope, *statement.decorator_list]
            )
        elif isinstance(
            statement, ast.FunctionDef | ast.AsyncFunctionDef
        ) and statement.name.startswith("test"):
            marks = [*scope, *statement.decorator_list]
            yield MarkedTest(
                "::".join((*path, statement.name)),
                frozenset().union(*(mark_names(mark) for mark in marks)),
                tuple(case for mark in marks for case in _param_marks(mark)),
            )


def marked_tests(tree: ast.Module) -> list[MarkedTest]:
    """Return the tests pytest collects from a module, in order, with their marks.

    Those are its ``test*`` functions and the ``test*`` methods of its ``Test*`` classes,
    nested classes included. A function nested in another function is not a test.
    """
    return list(_tests_in(tree.body, (), ()))


def tests_outside_acl(tree: ast.Module) -> list[str]:
    """Return the tests that do not carry ``acl`` on every case.

    A test is wholly in the group when the module, a class around it or its own
    decorators name ``acl``. A mark given in a ``pytest.param`` covers only that case.
    """
    return [test.name for test in marked_tests(tree) if ACL_MARK not in test.marks]
