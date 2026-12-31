"""Builds the parser registry from the default families or from given ones."""

from __future__ import annotations

from collections.abc import Iterable

from harborrag_adapters.parsers.common.base import HarborParser
from harborrag_adapters.parsers.engines.anydoc import (
    AnyDocDocumentEngine,
    AnyDocPresentationEngine,
    AnyDocSpreadsheetEngine,
)
from harborrag_adapters.parsers.engines.csv import CsvSpreadsheetEngine
from harborrag_adapters.parsers.engines.epub import EpubDocumentEngine
from harborrag_adapters.parsers.engines.html import HtmlMarkupEngine
from harborrag_adapters.parsers.engines.json import JsonStructuredEngine
from harborrag_adapters.parsers.engines.markdown import MarkdownMarkupEngine
from harborrag_adapters.parsers.engines.ocr_server import OcrServerEngine
from harborrag_adapters.parsers.engines.plain_text import PlainTextEngine
from harborrag_adapters.parsers.families import (
    HarborDocumentParser,
    HarborMarkupParser,
    HarborPresentationParser,
    HarborSpreadsheetParser,
    HarborStructuredParser,
    HarborTextParser,
)
from harborrag_adapters.parsers.image import HarborImageParser
from harborrag_adapters.parsers.pdf import HarborPDFParser
from harborrag_adapters.parsers.registry import HarborParserRegistry


class HarborParserFactory:
    """Build parser families and register the formats they read."""

    def create_registry(
        self, *, families: Iterable[HarborParser] | None = None
    ) -> HarborParserRegistry:
        """Build a registry.

        Args:
            families: Families to register. None registers the default ones, which
                have no page reader set up and so read no PDF or image.

        Returns:
            A new registry.
        """
        registry = HarborParserRegistry()
        for parser in self._default_families() if families is None else families:
            registry.register_family(parser)
        return registry

    @staticmethod
    def _default_families() -> tuple[HarborParser, ...]:
        return (
            HarborPresentationParser((AnyDocPresentationEngine(),)),
            HarborDocumentParser((AnyDocDocumentEngine(), EpubDocumentEngine())),
            HarborSpreadsheetParser((AnyDocSpreadsheetEngine(), CsvSpreadsheetEngine())),
            HarborPDFParser(OcrServerEngine()),
            HarborImageParser(OcrServerEngine()),
            HarborMarkupParser((HtmlMarkupEngine(), MarkdownMarkupEngine())),
            HarborStructuredParser((JsonStructuredEngine(),)),
            HarborTextParser((PlainTextEngine(),)),
        )
