"""Model loads fetch no compiled kernels from the Hugging Face Hub unless an operator allows it."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from harborrag_adapters.parsers.pdf.engines.docling.engine import DoclingPDFEngine
from harborrag_adapters.parsers.pdf.engines.mineru.config import MinerUPDFConfig
from harborrag_adapters.parsers.pdf.engines.mineru.engine import MinerUPDFEngine

pytestmark = pytest.mark.unit

SWITCH = "USE_HUB_KERNELS"

operator_setting = pytest.mark.parametrize(
    ("operator_value", "expected"),
    [(None, "NO"), ("YES", "YES")],
    ids=["unset", "operator-allows-kernels"],
)


def _set_switch(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    # Set first, so that teardown also removes a value the engine adds.
    monkeypatch.setenv(SWITCH, value or "")
    if value is None:
        monkeypatch.delenv(SWITCH)


@pytest.mark.whitebox
@operator_setting
def test_docling_builds_its_converter_with_hub_kernels_off_by_default(
    monkeypatch: pytest.MonkeyPatch, operator_value: str | None, expected: str
) -> None:
    seen: list[str | None] = []

    def _document_converter(**_kwargs: Any) -> SimpleNamespace:
        seen.append(os.environ.get(SWITCH))
        return SimpleNamespace()

    base_models = ModuleType("docling.datamodel.base_models")
    base_models.__dict__["InputFormat"] = SimpleNamespace(PDF="pdf")
    document_converter = ModuleType("docling.document_converter")
    document_converter.__dict__["DocumentConverter"] = _document_converter
    document_converter.__dict__["PdfFormatOption"] = SimpleNamespace
    for name in ("docling", "docling.datamodel"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    monkeypatch.setitem(sys.modules, base_models.__name__, base_models)
    monkeypatch.setitem(sys.modules, document_converter.__name__, document_converter)
    _set_switch(monkeypatch, operator_value)

    DoclingPDFEngine(pipeline_options=SimpleNamespace())._converter()

    assert seen == [expected]


@pytest.mark.whitebox
@pytest.mark.skipif(os.name != "posix", reason="needs a POSIX shell script")
@operator_setting
def test_mineru_process_gets_hub_kernels_off_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, operator_value: str | None, expected: str
) -> None:
    _set_switch(monkeypatch, operator_value)

    assert _switch_seen_by_mineru(tmp_path) == expected


@pytest.mark.whitebox
@pytest.mark.skipif(os.name != "posix", reason="needs a POSIX shell script")
def test_mineru_env_option_can_turn_hub_kernels_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_switch(monkeypatch, None)

    assert _switch_seen_by_mineru(tmp_path, env={SWITCH: "YES"}) == "YES"


def _switch_seen_by_mineru(tmp_path: Path, env: dict[str, str] | None = None) -> str:
    seen = tmp_path / "seen"
    script = tmp_path / "fake-mineru"
    script.write_text(f'#!/bin/sh\nprintf %s "${SWITCH}" > "{seen}"\n', encoding="utf-8")
    script.chmod(0o700)
    engine = MinerUPDFEngine(MinerUPDFConfig(executable=str(script), env=env or {}))
    engine._run([str(script)], private_paths=())
    return seen.read_text(encoding="utf-8")
