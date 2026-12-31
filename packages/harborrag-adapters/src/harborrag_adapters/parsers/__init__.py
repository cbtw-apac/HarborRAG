"""Parsers grouped by file family, their engines and the factory that picks one.

An engine imports its library when it parses, so importing this package needs
no optional dependency. Runtime imports parsers only from this package.

Start from: HarborParserFactory, HarborParserRegistry.
"""

from harborrag_adapters.parsers.common.base import HarborParser, HarborParserEngine
from harborrag_adapters.parsers.common.family import HarborSingleEngineFamilyParser
from harborrag_adapters.parsers.common.models import ParseRequest, ParseResult
from harborrag_adapters.parsers.common.ocr_server import OcrServerConfig, OcrServerEngine
from harborrag_adapters.parsers.common.pages import HarborPageEngine
from harborrag_adapters.parsers.document.engines.docx.engine import DocxDocumentEngine
from harborrag_adapters.parsers.document.engines.epub.engine import EpubDocumentEngine
from harborrag_adapters.parsers.document.parser import HarborDocumentParser
from harborrag_adapters.parsers.errors import PageReaderDownError, ParserUnavailableError
from harborrag_adapters.parsers.factory import HarborParserFactory
from harborrag_adapters.parsers.image.config import ImageParserConfig
from harborrag_adapters.parsers.image.engines.liteparse.config import LiteParseImageConfig
from harborrag_adapters.parsers.image.engines.liteparse.engine import LiteParseImageEngine
from harborrag_adapters.parsers.image.parser import HarborImageParser
from harborrag_adapters.parsers.markup.engines.html.engine import HtmlMarkupEngine
from harborrag_adapters.parsers.markup.engines.markdown.engine import MarkdownMarkupEngine
from harborrag_adapters.parsers.markup.parser import HarborMarkupParser
from harborrag_adapters.parsers.pdf.config import PDFParserConfig
from harborrag_adapters.parsers.pdf.engines.liteparse.config import LiteParsePDFConfig
from harborrag_adapters.parsers.pdf.engines.liteparse.engine import LiteParsePDFEngine
from harborrag_adapters.parsers.pdf.parser import HarborPDFParser
from harborrag_adapters.parsers.presentation.engines.python_pptx.engine import (
    PythonPptxPresentationEngine,
)
from harborrag_adapters.parsers.presentation.parser import HarborPresentationParser
from harborrag_adapters.parsers.registry import HarborParserRegistry
from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import CsvSpreadsheetEngine
from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import ExcelSpreadsheetEngine
from harborrag_adapters.parsers.spreadsheet.parser import HarborSpreadsheetParser
from harborrag_adapters.parsers.structured.engines.json.engine import JsonStructuredEngine
from harborrag_adapters.parsers.structured.parser import HarborStructuredParser
from harborrag_adapters.parsers.text.engines.plain_text.engine import PlainTextEngine
from harborrag_adapters.parsers.text.parser import HarborTextParser

__all__ = [
    "CsvSpreadsheetEngine",
    "DocxDocumentEngine",
    "EpubDocumentEngine",
    "ExcelSpreadsheetEngine",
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
    "LiteParseImageConfig",
    "LiteParseImageEngine",
    "LiteParsePDFConfig",
    "LiteParsePDFEngine",
    "MarkdownMarkupEngine",
    "OcrServerConfig",
    "OcrServerEngine",
    "PDFParserConfig",
    "PageReaderDownError",
    "ParseRequest",
    "ParseResult",
    "ParserUnavailableError",
    "PlainTextEngine",
    "PythonPptxPresentationEngine",
]
