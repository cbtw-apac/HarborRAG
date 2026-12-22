"""Every parser engine must treat a 0-byte source the same way: succeed with
empty output instead of raising.

Text-oriented engines (CSV, Markdown, HTML, plain text, Excel) already get
this for free -- running zero bytes through their normal decode path just
happens to produce empty content. Format-sniffing engines (docx, odt, pptx,
epub, image OCR, JSON) instead raise trying to open/parse an empty stream as
their format ("File is not a zip file", "cannot identify image file",
"Expecting value"). This module pins the same contract across all of them so
a 0-byte file behaves identically regardless of which engine handles it.
"""

from __future__ import annotations

import pytest

from harborrag_adapters.parsers.document.engines.docx.engine import DocxDocumentEngine
from harborrag_adapters.parsers.document.engines.epub.engine import EpubDocumentEngine
from harborrag_adapters.parsers.document.engines.msword.engine import MsWordBinaryDocumentEngine
from harborrag_adapters.parsers.document.engines.odt.engine import OdtDocumentEngine
from harborrag_adapters.parsers.image.engines.ocr.engine import OcrImageEngine
from harborrag_adapters.parsers.markup.engines.html.engine import HtmlMarkupEngine
from harborrag_adapters.parsers.markup.engines.markdown.engine import MarkdownMarkupEngine
from harborrag_adapters.parsers.pdf.parser import HarborPDFParser
from harborrag_adapters.parsers.presentation.engines.msppt.engine import (
    MsPowerPointBinaryPresentationEngine,
)
from harborrag_adapters.parsers.presentation.engines.python_pptx.engine import (
    PythonPptxPresentationEngine,
)
from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import CsvSpreadsheetEngine
from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import ExcelSpreadsheetEngine
from harborrag_adapters.parsers.structured.engines.json.engine import JsonStructuredEngine
from harborrag_adapters.parsers.text.engines.plain_text.engine import PlainTextEngine
from harborrag_core.domain.parser import ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.blackbox]


@pytest.mark.parametrize(
    ("parser", "filename"),
    [
        (DocxDocumentEngine(), "empty.docx"),
        (MsWordBinaryDocumentEngine(), "empty.doc"),
        (MsPowerPointBinaryPresentationEngine(), "empty.ppt"),
        (OdtDocumentEngine(), "empty.odt"),
        (PythonPptxPresentationEngine(), "empty.pptx"),
        (EpubDocumentEngine(), "empty.epub"),
        (OcrImageEngine(), "empty.png"),
        (JsonStructuredEngine(), "empty.json"),
        (CsvSpreadsheetEngine(), "empty.csv"),
        (ExcelSpreadsheetEngine(), "empty.xlsx"),
        (HtmlMarkupEngine(), "empty.html"),
        (MarkdownMarkupEngine(), "empty.md"),
        (PlainTextEngine(), "empty.txt"),
    ],
)
def test_engine_succeeds_with_empty_output_for_zero_byte_input(parser, filename):
    document = parser.parse(ParseInput(content=b"", filename=filename))

    assert document.content == ""
    assert document.elements == []
    assert document.warnings is None


def test_pdf_family_returns_empty_content_for_zero_byte_input_without_trying_engines():
    """The PDF family has its own multi-engine fallback router (unlike the
    single-engine formats above), so the empty-input short-circuit lives at
    `HarborPDFParser` instead of on any one engine -- covered here rather than
    parametrized alongside the single-engine parsers."""
    document = HarborPDFParser(backends=[], min_content_chars=10).parse_input(
        ParseInput(content=b"", filename="empty.pdf")
    )

    assert document.content == ""
    assert document.elements == []
    assert document.metadata["pdf_engine"] == "empty-input"
