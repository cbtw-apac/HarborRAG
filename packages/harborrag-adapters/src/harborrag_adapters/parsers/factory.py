"""Builds the parser registry from the default families or from given ones."""

from __future__ import annotations

from collections.abc import Iterable

from harborrag_adapters.parsers.common.base import HarborParser
from harborrag_adapters.parsers.document.engines.docx.engine import DocxDocumentEngine
from harborrag_adapters.parsers.document.engines.epub.engine import EpubDocumentEngine
from harborrag_adapters.parsers.document.engines.msword.engine import MsWordBinaryDocumentEngine
from harborrag_adapters.parsers.document.engines.odt.engine import OdtDocumentEngine
from harborrag_adapters.parsers.document.parser import HarborDocumentParser
from harborrag_adapters.parsers.image.engines.liteparse.engine import LiteParseImageEngine
from harborrag_adapters.parsers.image.parser import HarborImageParser
from harborrag_adapters.parsers.markup.engines.html.engine import HtmlMarkupEngine
from harborrag_adapters.parsers.markup.engines.markdown.engine import MarkdownMarkupEngine
from harborrag_adapters.parsers.markup.parser import HarborMarkupParser
from harborrag_adapters.parsers.pdf.engines.liteparse.engine import LiteParsePDFEngine
from harborrag_adapters.parsers.pdf.parser import HarborPDFParser
from harborrag_adapters.parsers.presentation.engines.msppt.engine import (
    MsPowerPointBinaryPresentationEngine,
)
from harborrag_adapters.parsers.presentation.engines.python_pptx.engine import (
    PythonPptxPresentationEngine,
)
from harborrag_adapters.parsers.presentation.parser import HarborPresentationParser
from harborrag_adapters.parsers.registry import HarborParserRegistry
from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import CsvSpreadsheetEngine
from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
    ExcelSpreadsheetEngine,
)
from harborrag_adapters.parsers.spreadsheet.parser import HarborSpreadsheetParser
from harborrag_adapters.parsers.structured.engines.json.engine import JsonStructuredEngine
from harborrag_adapters.parsers.structured.parser import HarborStructuredParser
from harborrag_adapters.parsers.text.engines.plain_text.engine import PlainTextEngine
from harborrag_adapters.parsers.text.parser import HarborTextParser


class HarborParserFactory:
    """Build parser families and register the formats they read."""

    def create_registry(
        self, *, families: Iterable[HarborParser] | None = None
    ) -> HarborParserRegistry:
        """Build a registry.

        Args:
            families: Families to register; the default ones when None.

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
            HarborPresentationParser(
                (PythonPptxPresentationEngine(), MsPowerPointBinaryPresentationEngine())
            ),
            HarborDocumentParser(
                (
                    DocxDocumentEngine(),
                    MsWordBinaryDocumentEngine(),
                    OdtDocumentEngine(),
                    EpubDocumentEngine(),
                )
            ),
            HarborSpreadsheetParser((ExcelSpreadsheetEngine(), CsvSpreadsheetEngine())),
            HarborPDFParser(LiteParsePDFEngine()),
            HarborImageParser(LiteParseImageEngine()),
            HarborMarkupParser((HtmlMarkupEngine(), MarkdownMarkupEngine())),
            HarborStructuredParser((JsonStructuredEngine(),)),
            HarborTextParser((PlainTextEngine(),)),
        )
