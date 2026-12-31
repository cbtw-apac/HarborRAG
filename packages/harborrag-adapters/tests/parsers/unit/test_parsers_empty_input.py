"""Every parser engine must treat a 0-byte source the same way: succeed with
empty output instead of raising.

Engines that decode text (CSV, Markdown, HTML, plain text) get this for free.
Engines that open a container (AnyDoc, EPUB, JSON) would raise on zero bytes
instead. This module pins the same contract across all of them, whichever
engine handles the file. PDFs and images are covered in ``test_page_families``.
"""

from __future__ import annotations

import pytest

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
from harborrag_adapters.parsers.engines.plain_text import PlainTextEngine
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
