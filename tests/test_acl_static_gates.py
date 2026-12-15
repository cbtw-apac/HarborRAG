"""Static gates over shipped source: no testing imports, and no system context on a read path."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ROOT = Path(__file__).resolve().parents[1]
TESTING_COMPONENT = "testing"
PACKAGE_PREFIX = "harborrag_"


MIN_SCANNED_SOURCE_FILES = 100
"""Fewer shipped source files than this means the scan lost its glob."""
CHECKED_PACKAGE = "harborrag_core.security"

FUTURE_READ_PATH = "packages/harborrag-runtime/src/harborrag_runtime/application/search.py"
"""The search use case Task 9.7 adds; the gate scans it once it exists."""
READ_PATHS = (
    "packages/harborrag-engine/src/harborrag_engine/retrieval",
    "packages/harborrag-engine/src/harborrag_engine/tools",
    "packages/harborrag-engine/src/harborrag_engine/chat",
    "packages/harborrag-runtime/src/harborrag_runtime/retrieval",
    "packages/harborrag-runtime/src/harborrag_runtime/application/chat",
    FUTURE_READ_PATH,
    "packages/harborrag-runtime/src/harborrag_runtime/sdk",
    "packages/harborrag-runtime/src/harborrag_runtime/composition/readers.py",
    "packages/harborrag-runtime/src/harborrag_runtime/chat",
    "packages/harborrag-app/src/harborrag_app",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server",
)
"""Source that serves a caller's reads. Every path must exist, except ``FUTURE_READ_PATH``."""
SYSTEM_CONTEXT_CLASSES = frozenset({"AccessContext", "StorageOperationContext"})
MIN_SCANNED_READ_FILES = 210
"""Fewer read-path files than this means files moved out from under a listed directory."""
RETRIEVAL_SERVICE = "packages/harborrag-engine/src/harborrag_engine/retrieval/service/service.py"


def _src_modules() -> Iterator[Path]:
    for path in sorted(ROOT.glob("packages/*/src/**/*.py")):
        if TESTING_COMPONENT not in path.relative_to(ROOT).parts:
            yield path


def _is_testing_module(module: str) -> bool:
    parts = module.split(".")
    return parts[0].startswith(PACKAGE_PREFIX) and TESTING_COMPONENT in parts[1:]


def _importing_package(path: Path) -> str:
    """Return the dotted package that relative imports in ``path`` resolve against."""
    parts = path.relative_to(ROOT).parts
    return ".".join(parts[3:-1])


def _absolute_module(node: ast.ImportFrom, package: str) -> str:
    """Return the dotted module a ``from`` import names, resolved against ``package``."""
    if node.level == 0:
        return node.module or ""
    base = package.split(".")
    base = base[: len(base) - (node.level - 1)]
    return ".".join([*base, *([node.module] if node.module else [])])


def _testing_imports(source: str, package: str) -> Iterator[int]:
    """Yield the line of each import in ``source`` that reaches a HarborRAG ``testing`` module."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(_is_testing_module(alias.name) for alias in node.names):
                yield node.lineno
        elif isinstance(node, ast.ImportFrom):
            module = _absolute_module(node, package)
            names = [f"{module}.{alias.name}" for alias in node.names]
            if _is_testing_module(module) or any(map(_is_testing_module, names)):
                yield node.lineno


def test_src_modules_do_not_import_testing_modules() -> None:
    """Shipped source never imports a ``testing`` module of a HarborRAG package.

    Mutant killed: ``from harborrag_core.testing.acl_bypass import BYPASS_TESTS`` added to
    ``harborrag_core/security/canary_corpus.py``.
    """
    sources = list(_src_modules())
    offences = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in sources
        for line in _testing_imports(path.read_text(encoding="utf-8"), _importing_package(path))
    ]

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("import harborrag_core.testing.x\n", True),
        ("from harborrag_core.testing import x\n", True),
        ("from harborrag_core import testing\n", True),
        ("from ..testing import x\n", True),
        ("from .testing.y import z\n", True),
        ("from .. import testing\n", True),
        ("from harborrag_core.security import context\n", False),
        ("from .context import AccessContext\n", False),
        ("import harborrag_core.security\n", False),
    ],
)
def test_the_checker_flags_testing_imports_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags absolute and relative imports of a ``testing`` module.

    Mutants killed: relative imports skipped (``node.level == 0`` only), and ``from
    package import testing`` read as the package alone.
    """
    assert bool(list(_testing_imports(source, CHECKED_PACKAGE))) is flagged


def _read_path_modules() -> list[Path]:
    """Return the Python files under ``READ_PATHS``, skipping ``FUTURE_READ_PATH`` until it exists."""
    modules: list[Path] = []
    for relative in READ_PATHS:
        path = ROOT / relative
        if path.is_dir():
            modules.extend(sorted(path.rglob("*.py")))
        elif path.is_file():
            modules.append(path)
    return modules


def test_every_read_path_exists() -> None:
    """Each listed read path exists, so a renamed or moved one cannot drop out of the gate.

    Mutant killed: a listed directory renamed, such as ``harborrag_mcp_server``, which the
    scanned-file floor alone would not notice.
    """
    missing = [
        relative
        for relative in READ_PATHS
        if relative != FUTURE_READ_PATH and not (ROOT / relative).exists()
    ]

    assert missing == []


def _system_context_calls(source: str) -> Iterator[int]:
    """Yield the line of each ``AccessContext.system(`` or ``StorageOperationContext.system(``."""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = node.func.value
        name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", None)
        if node.func.attr == "system" and name in SYSTEM_CONTEXT_CLASSES:
            yield node.lineno


def test_no_system_context_on_the_read_path() -> None:
    """No module that serves a caller's reads builds a system context.

    A system context is a whole-tenant scope, which the vector filter honours, so one on a
    read path would search the whole tenant whatever the caller may read.

    Mutant killed: a read path that passes an explicit system context, such as
    ``StorageOperationContext.system(tenant_id)`` restored in ``_retrieval_context``.
    """
    modules = _read_path_modules()
    offences = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in modules
        for line in _system_context_calls(path.read_text(encoding="utf-8"))
    ]

    assert len(modules) > MIN_SCANNED_READ_FILES
    assert ROOT / RETRIEVAL_SERVICE in modules
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("AccessContext.system(tenant)\n", True),
        ("StorageOperationContext.system(tenant, operation_kind='retrieval')\n", True),
        ("security.AccessContext.system(tenant)\n", True),
        ("AccessContext(principal_id='p', tenant_id=tenant)\n", False),
        ("StorageOperationContext.for_access(access)\n", False),
        ("platform.system()\n", False),
    ],
)
def test_the_checker_flags_system_contexts_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags a system context built by name or through a module, and nothing else.

    Mutant killed: only bare ``AccessContext.system(`` names checked, so a context built
    through its module goes unseen.
    """
    assert bool(list(_system_context_calls(source))) is flagged
