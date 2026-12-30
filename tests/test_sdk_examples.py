"""The SDK examples in the docs build a caller whose search can read documents."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from harborrag_core.security import AccessContext, AccessScope
from harborrag_engine.retrieval.access_guards import readable_scope

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PAGES = (
    "docs/users/configuration/workspace-mode.md",
    "docs/users/python-sdk/README.md",
    "packages/harborrag/README.md",
)
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```", re.DOTALL | re.MULTILINE)


def _documented_contexts(page: str) -> list[AccessContext]:
    """Build each ``AccessContext`` of a page with its example's imports and assignments."""
    contexts: list[AccessContext] = []
    for block in PYTHON_BLOCK.findall((ROOT / page).read_text(encoding="utf-8")):
        example = ast.parse(block)
        calls = [
            node
            for node in ast.walk(example)
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "AccessContext"
        ]
        if not calls:
            continue
        setup = [node for node in example.body if isinstance(node, ast.ImportFrom | ast.Assign)]
        names: dict[str, object] = {}
        exec(compile(ast.Module(setup, type_ignores=[]), page, "exec"), names)
        contexts += [eval(ast.unparse(call), names) for call in calls]
    return contexts


@pytest.mark.parametrize("page", EXAMPLE_PAGES)
def test_documented_access_context_has_a_readable_scope(page: str) -> None:
    """Kills an example that leaves ``scope`` out, whose search returns nothing."""
    contexts = _documented_contexts(page)

    assert contexts, f"{page} builds no AccessContext"
    for access in contexts:
        assert readable_scope(access) == AccessScope.whole_tenant(access.tenant_id)
