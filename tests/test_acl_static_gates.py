"""Static gate that keeps production modules from importing testing modules."""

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
