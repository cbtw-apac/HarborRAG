from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType

import pytest

from harborrag_core.domain.parser import ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.graybox]


def _bootstrap() -> ModuleType:
    """Import the smoke bootstrap package fresh, as a run of the standalone script does."""
    connectors_dir = Path(__file__).parents[1] / "smoke"
    if str(connectors_dir) not in sys.path:
        sys.path.insert(0, str(connectors_dir))
    for name in [key for key in sys.modules if key == "bootstrap" or key.startswith("bootstrap.")]:
        del sys.modules[name]
    import bootstrap

    return bootstrap


def test_build_harbor_parser_reads_pdfs_and_images_with_the_configured_engine(
    capsys: pytest.CaptureFixture[str],
) -> None:
    harbor_parser = _bootstrap().build_harbor_parser()

    assert harbor_parser.create("pdf").engine.name == "ocr-server"
    assert harbor_parser.create("image").engine.name == "ocr-server"
    assert "[parsers] image engine=ocr-server" in capsys.readouterr().out


def test_build_harbor_parser_routes_a_local_image_by_suffix_alone() -> None:
    harbor_parser = _bootstrap().build_harbor_parser()

    resolved = harbor_parser.parser_for(ParseInput(content=b"image bytes", filename="scan.png"))

    assert resolved is not None
    assert resolved.parser_name == "image"
