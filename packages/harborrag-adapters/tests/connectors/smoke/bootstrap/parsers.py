"""The parser registry the smoke scripts parse with."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .catalogs import parser_catalog
from .ocr_server import apply_host_ocr_server_url

if TYPE_CHECKING:
    from harborrag_adapters.parsers import HarborParserRegistry


def build_harbor_parser() -> HarborParserRegistry:
    """Build the parsers `config/ingestion/parsers.yaml` enables, as the worker does.

    The OCR server URL is retargeted for this host afterwards, because the
    configured value may name a container-only DNS alias. The engines that read
    PDFs and images are printed, so a run says what it exercised.
    """
    harbor_parser = parser_catalog().build_registry()
    apply_host_ocr_server_url(harbor_parser)
    for name in ("pdf", "image"):
        print(f"[parsers] {name} engine={harbor_parser.create(name).engine.name}")
    return harbor_parser
