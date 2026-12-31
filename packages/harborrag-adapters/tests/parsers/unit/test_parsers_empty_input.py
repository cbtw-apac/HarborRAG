"""Every parser engine must treat a 0-byte source the same way: succeed with
empty output instead of raising.

Engines that decode text (CSV, Markdown, HTML, plain text) get this for free.
Engines that open a container (AnyDoc, EPUB, JSON) would raise on zero bytes
instead. This module pins the same contract across all of them, whichever
engine handles the file. PDFs and images are covered in ``test_page_families``.
"""

from __future__ import annotations

import pytest

from harborrag_adapters.parsers.document.engines.anydoc.engine import AnyDocDocumentEngine
from harborrag_adapters.parsers.document.engines.epub.engine import EpubDocumentEngine
from harborrag_adapters.parsers.markup.engines.html.engine import HtmlMarkupEngine
from harborrag_adapters.parsers.markup.engines.markdown.engine import MarkdownMarkupEngine
from harborrag_adapters.parsers.presentation.engines.anydoc.engine import (
    AnyDocPresentationEngine,
)
from harborrag_adapters.parsers.spreadsheet.engines.anydoc.engine import AnyDocSpreadsheetEngine
from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import CsvSpreadsheetEngine
from harborrag_adapters.parsers.structured.engines.json.engine import JsonStructuredEngine
from harborrag_adapters.parsers.text.engines.plain_text.engine import PlainTextEngine
from harborrag_core.domain.parser import ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.blackbox]


@pytest.mark.parametrize(
    ("parser", "filename"),
    [
        (AnyDocDocumentEngine(), "empty.docx"),
        (AnyDocPresentationEngine(), "empty.pptx"),
        (EpubDocumentEngine(), "empty.epub"),
        (JsonStructuredEngine(), "empty.json"),
        (CsvSpreadsheetEngine(), "empty.csv"),
        (AnyDocSpreadsheetEngine(), "empty.xlsx"),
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
