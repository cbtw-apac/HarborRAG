"""Parsers grouped by file family, their engines and the factory that picks one.

An engine imports its library when it parses, so importing this package needs
no optional dependency. Runtime imports parsers only from this package.

Start from: HarborParserFactory, HarborParserRegistry.
"""

from harborrag_adapters.parsers.common.base import HarborParser, HarborParserEngine
from harborrag_adapters.parsers.common.family import HarborSingleEngineFamilyParser
from harborrag_adapters.parsers.common.models import ParseRequest, ParseResult
from harborrag_adapters.parsers.common.pages import HarborPageEngine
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
from harborrag_adapters.parsers.engines.ocr_server import OcrServerConfig, OcrServerEngine
from harborrag_adapters.parsers.engines.plain_text import PlainTextEngine
from harborrag_adapters.parsers.errors import PageReaderDownError, ParserUnavailableError
from harborrag_adapters.parsers.factory import HarborParserFactory
from harborrag_adapters.parsers.families import (
    HarborDocumentParser,
    HarborMarkupParser,
    HarborPresentationParser,
    HarborSpreadsheetParser,
    HarborStructuredParser,
    HarborTextParser,
)
from harborrag_adapters.parsers.image import HarborImageParser, ImageParserConfig
from harborrag_adapters.parsers.pdf import HarborPDFParser, PDFParserConfig
from harborrag_adapters.parsers.registry import HarborParserRegistry

__all__ = [
    "AnyDocDocumentEngine",
    "AnyDocPresentationEngine",
    "AnyDocSpreadsheetEngine",
    "CsvSpreadsheetEngine",
    "EpubDocumentEngine",
    "HarborDocumentParser",
    "HarborImageParser",
    "HarborMarkupParser",
    "HarborPDFParser",
    "HarborPageEngine",
    "HarborParser",
    "HarborParserEngine",
    "HarborParserFactory",
    "HarborParserRegistry",
    "HarborPresentationParser",
    "HarborSingleEngineFamilyParser",
    "HarborSpreadsheetParser",
    "HarborStructuredParser",
    "HarborTextParser",
    "HtmlMarkupEngine",
    "ImageParserConfig",
    "JsonStructuredEngine",
    "MarkdownMarkupEngine",
    "OcrServerConfig",
    "OcrServerEngine",
    "PDFParserConfig",
    "PageReaderDownError",
    "ParseRequest",
    "ParseResult",
    "ParserUnavailableError",
    "PlainTextEngine",
]
