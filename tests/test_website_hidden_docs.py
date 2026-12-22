"""The website builder publishes no page from a hidden folder under ``docs``."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_HIDDEN = Path("docs/.harborrag-acl-canary/CANARY-TENANT-A/employees")


def test_build_skips_hidden_folders_under_docs(builder: object) -> None:
    """A page in a hidden folder under ``docs`` gets no output and no nav entry.

    Mutant killed: the docs walk keeps a plain ``rglob``, which publishes the canary
    corpus files the reset writes into the folder the dev stack mounts.
    """
    _HIDDEN.mkdir(parents=True)
    (_HIDDEN / "canary.md").write_text("# Canary\n\nCANARY-EMPLOYEES\n", encoding="utf-8")

    structure = builder.build_docs_structure()  # type: ignore[attr-defined]

    paths = [child["path"] for child in structure["children"]]
    assert all(".harborrag-acl-canary" not in path for path in paths)
    assert "installation.md" in paths
    output = builder.output_dir / "docs"  # type: ignore[attr-defined]
    assert not (output / ".harborrag-acl-canary").exists()


def test_directory_indexes_skip_hidden_folders_under_docs(builder: object) -> None:
    """A hidden folder's README under ``docs`` gets no ``index.html``.

    Mutant killed: the directory walk keeps a plain ``rglob`` and renders it.
    """
    _HIDDEN.mkdir(parents=True)
    (_HIDDEN / "README.md").write_text("# Hidden\n\nCANARY-EMPLOYEES\n", encoding="utf-8")
    Path("docs/guide").mkdir()
    Path("docs/guide/README.md").write_text("# Guide\n\nVisible.\n", encoding="utf-8")

    builder.generate_directory_indexes()  # type: ignore[attr-defined]

    output = builder.output_dir / "docs"  # type: ignore[attr-defined]
    assert (output / "guide" / "index.html").exists()
    assert not (output / ".harborrag-acl-canary").exists()
