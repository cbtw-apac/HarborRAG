"""HarborRAG publishes two distributions: ``harborrag`` and ``harborrag-mcp-server``."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
LAYERS = (
    "harborrag",
    "harborrag_core",
    "harborrag_adapters",
    "harborrag_engine",
    "harborrag_memory",
    "harborrag_runtime",
    "harborrag_app",
)

pytestmark = pytest.mark.unit


def _toml(path: str) -> dict[str, Any]:
    return tomllib.loads((ROOT / path).read_text(encoding="utf-8"))


def test_only_two_distributions_are_declared() -> None:
    declared = sorted(
        path.relative_to(ROOT).as_posix() for path in ROOT.glob("packages/*/pyproject.toml")
    )
    assert declared == ["packages/harborrag-mcp-server/pyproject.toml"]
    assert _toml("pyproject.toml")["project"]["name"] == "harborrag"


def test_root_wheel_ships_every_layer() -> None:
    packages = _toml("pyproject.toml")["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert sorted(Path(package).name for package in packages) == sorted(LAYERS)
    assert all((ROOT / package / "__init__.py").is_file() for package in packages)


def test_mcp_server_pins_the_product_wheel_exactly() -> None:
    version = _toml("pyproject.toml")["project"]["version"]
    mcp = _toml("packages/harborrag-mcp-server/pyproject.toml")["project"]
    assert mcp["version"] == version
    assert f"harborrag=={version}" in mcp["dependencies"]
    assert not [d for d in mcp["dependencies"] if d.startswith("harborrag-")]
    assert mcp["optional-dependencies"]["reader"] == [f"harborrag[reader]=={version}"]


def test_no_extra_refers_to_a_removed_distribution() -> None:
    extras = _toml("pyproject.toml")["project"]["optional-dependencies"]
    flat = [requirement for values in extras.values() for requirement in values]
    assert not [r for r in flat if r.startswith(("harborrag", "langchain-core"))]
    assert not {"cli", "memory", "durable", "mcp", "dev", "docs", "test"} & extras.keys()
    assert {"asyncpg>=0.30,<1", "temporalio>=1.37,<2"} <= set(extras["local"])


def test_the_cli_reports_the_product_version() -> None:
    import harborrag_app

    assert harborrag_app.__version__ == _toml("pyproject.toml")["project"]["version"]
