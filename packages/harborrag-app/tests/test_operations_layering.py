"""The shared operations layer and the CLI must not depend on the HTTP package.

Only the CLI builds the local operator. HTTP takes its caller from the key check alone.
"""

import ast
from pathlib import Path
from typing import get_args, get_type_hints

import pytest

import harborrag_app
from harborrag_app.api.auth.access import AuthorizedRequest, authorize_request
from harborrag_app.api.dependencies import operation_scope

pytestmark = pytest.mark.unit

APP_ROOT = Path(harborrag_app.__file__).parent
SOURCE_ROOTS = tuple(sorted(APP_ROOT.parents[2].glob("*/src")))
"""The ``src`` folder of every package in the repository."""
API = "harborrag_app.api"
CLI = "harborrag_app.cli"
LOCAL_OPERATOR_NAMES = frozenset({"local_operator_access", "LOCAL_OPERATOR_GROUP"})
"""The names that build or identify the CLI's local operator."""
LOCAL_OPERATOR_GROUP_DEFINITION = {"harborrag_core.schemas.ids": {"LOCAL_OPERATOR_GROUP"}}
"""The one module outside the CLI allowed to name the local operator: core, defining its group."""


def _module_name(path: Path, root: Path = APP_ROOT.parent) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imported_modules(path: Path) -> set[str]:
    """Absolute dotted names a module imports, relative imports resolved, at any depth."""
    module = _module_name(path)
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = ".".join(package.split(".")[: len(package.split(".")) - node.level + 1])
                base = f"{anchor}.{base}" if base else anchor
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def _importers_of(folder: str, forbidden: tuple[str, ...]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted((APP_ROOT / folder).rglob("*.py")):
        hits = sorted(
            name
            for name in _imported_modules(path)
            if any(name == root or name.startswith(f"{root}.") for root in forbidden)
        )
        if hits:
            found[_module_name(path)] = hits
    return found


def _name_used(node: ast.AST) -> str | None:
    """The name a node defines, imports, reads or spells as a string, if it has one."""
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name) | ast.Constant(value=str() as name):
            return name
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            return name
        case ast.alias(name=name):
            return name.rpartition(".")[2]
        case _:
            return None


def _local_operator_references() -> dict[str, set[str]]:
    """The local operator's names each source module of any package uses, for those using any.

    Only files that spell one of the names are parsed.
    """
    found: dict[str, set[str]] = {}
    for root in SOURCE_ROOTS:
        for path in sorted(root.rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if not any(name in source for name in LOCAL_OPERATOR_NAMES):
                continue
            names = {_name_used(node) for node in ast.walk(ast.parse(source))}
            if names & LOCAL_OPERATOR_NAMES:
                found[_module_name(path, root)] = names & LOCAL_OPERATOR_NAMES
    return found


def _in_cli(module: str) -> bool:
    return module == CLI or module.startswith(f"{CLI}.")


class _ScopeCalls(ast.NodeVisitor):
    """Every ``Scope(...)`` call in a module, with its enclosing function and its access.

    Args:
        module: Dotted name of the module visited.

    Attributes:
        found: ``(module, function, access argument)`` of each call, in source order.
    """

    found: list[tuple[str, str, str]]

    def __init__(self, module: str) -> None:
        self._module = module
        self._function = "<module>"
        self.found = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Visit the function's body as its own enclosing function."""
        outer, self._function = self._function, node.name
        self.generic_visit(node)
        self._function = outer

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Visit an async function as ``visit_FunctionDef`` does."""
        self.visit_FunctionDef(node)

    def visit_Call(self, node: ast.Call) -> None:
        """Record a ``Scope`` call's access argument, then visit its arguments."""
        if _called_name(node.func) == "Scope":
            self.found.append((self._module, self._function, _access_argument(node)))
        self.generic_visit(node)


def _called_name(func: ast.expr) -> str | None:
    match func:
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return name
        case _:
            return None


def _access_argument(call: ast.Call) -> str:
    """The source of a ``Scope`` call's ``access``, keyword or third positional; else None."""
    for keyword in call.keywords:
        if keyword.arg == "access":
            return ast.unparse(keyword.value)
    return ast.unparse(call.args[2]) if len(call.args) > 2 else "None"


def _scopes_built_over_http() -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path in sorted((APP_ROOT / "api").rglob("*.py")):
        visitor = _ScopeCalls(_module_name(path))
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        found.extend(visitor.found)
    return found


def test_operations_imports_neither_api_nor_cli() -> None:
    """The operations layer imports neither transport."""
    assert _importers_of("operations", (API, CLI)) == {}


def test_cli_imports_no_api_module() -> None:
    """The CLI never imports the HTTP package."""
    assert _importers_of("cli", (API,)) == {}


@pytest.mark.acl
def test_local_operator_access_is_built_only_by_the_cli() -> None:
    """Only the CLI names the local operator, and HTTP scopes carry the key check's caller.

    The walk covers the source of every package. Outside the CLI, only core names the
    operator's group, where it defines it. The CLI's own module must name the local operator,
    so the walk cannot pass by finding nothing. HTTP imports nothing from the CLI directly,
    and the import-linter contract "HTTP never depends on the CLI" also refuses indirect
    imports. Every scope an HTTP route gets is built by ``operation_scope``, whose access is
    the verified request's and whose request comes from ``authorize_request``.

    Mutants killed: another package builds the local grant; an HTTP path that falls back to
    the local operator when no key is sent, such as ``operation_scope`` passing
    ``authorized.access or local_operator_access(...)`` or returning ``cli_scope(...)``;
    ``operation_scope`` building the scope without the key check's access.
    """
    referring = _local_operator_references()

    assert _importers_of("api", (CLI,)) == {}
    assert referring.get(f"{CLI}.local_mode") == LOCAL_OPERATOR_NAMES
    assert {
        module: names for module, names in referring.items() if not _in_cli(module)
    } == LOCAL_OPERATOR_GROUP_DEFINITION
    assert _scopes_built_over_http() == [
        (f"{API}.dependencies", "operation_scope", "authorized.access")
    ]
    request_type, key_check = get_args(
        get_type_hints(operation_scope, include_extras=True)["authorized"]
    )
    assert (request_type, key_check.dependency) == (AuthorizedRequest, authorize_request)
