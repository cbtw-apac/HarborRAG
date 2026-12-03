"""The layer ships in the ``harborrag`` distribution, built from the root ``pyproject.toml``."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement

pytestmark = pytest.mark.unit

PACKAGE = Path(__file__).resolve().parents[1]
REPOSITORY = PACKAGE.parents[1]


def _project() -> dict[str, Any]:
    document = tomllib.loads((REPOSITORY / "pyproject.toml").read_text(encoding="utf-8"))
    return dict(document["project"])


def _wheel_sources() -> list[Path]:
    document = tomllib.loads((REPOSITORY / "pyproject.toml").read_text(encoding="utf-8"))
    packages = document["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    return [REPOSITORY / package for package in packages]


def _names(requirements: list[str]) -> set[str]:
    return {Requirement(requirement).name for requirement in requirements}


def _declared_names() -> set[str]:
    project = _project()
    extras = project["optional-dependencies"].values()
    return _names([*project["dependencies"], *(item for extra in extras for item in extra)])


def _imported(module: str, *sources: Path) -> bool:
    pattern = re.compile(rf"^\s*(from|import)\s+{module}\b", re.MULTILINE)
    return any(
        pattern.search(path.read_text(encoding="utf-8"))
        for source in sources or (PACKAGE / "src",)
        for path in source.rglob("*.py")
    )


def test_harborrag_declares_no_library_its_layers_never_import() -> None:
    assert not _imported("cloudpickle", *_wheel_sources())
    assert "cloudpickle" not in _declared_names()


def test_runtime_source_leaves_jsonschema_to_the_engine() -> None:
    """The shared base declares jsonschema for the engine's tool budgets, not for the runtime."""
    assert not _imported("jsonschema")
    assert _imported("jsonschema", REPOSITORY / "packages/harborrag-engine/src")
    assert "jsonschema" in _names(_project()["dependencies"])


def test_the_base_declares_python_dotenv_which_the_checkout_env_reader_imports() -> None:
    assert _imported("dotenv")
    assert "python-dotenv" in _names(_project()["dependencies"])
