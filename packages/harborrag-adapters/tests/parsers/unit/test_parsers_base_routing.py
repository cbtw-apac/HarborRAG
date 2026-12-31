"""White-box unit tests for HarborParserEngine routing (can_parse, __init_subclass__)."""

from __future__ import annotations

from typing import ClassVar

import pytest

from harborrag_adapters.parsers.common.base import HarborParserEngine
from harborrag_adapters.parsers.common.inputs import normalize_suffix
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
from harborrag_core.domain.parser import ParsedDocument, ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.whitebox]


@pytest.mark.parametrize(
    ("parser", "filename", "content_type"),
    [
        (PlainTextEngine(), "notes.txt", None),
        (PlainTextEngine(), None, "text/plain"),
        (MarkdownMarkupEngine(), "doc.md", None),
        (MarkdownMarkupEngine(), None, "text/markdown"),
        (HtmlMarkupEngine(), "page.html", None),
        (HtmlMarkupEngine(), None, "text/html"),
        (CsvSpreadsheetEngine(), "table.csv", None),
        (CsvSpreadsheetEngine(), "table.tsv", None),
        (CsvSpreadsheetEngine(), None, "text/csv"),
        (JsonStructuredEngine(), "data.json", None),
        (JsonStructuredEngine(), None, "application/json"),
        (AnyDocDocumentEngine(), "report.docx", None),
        (AnyDocPresentationEngine(), "deck.pptx", None),
        (AnyDocSpreadsheetEngine(), "sheet.xlsx", None),
        (EpubDocumentEngine(), "book.epub", None),
    ],
)
def test_can_parse_matches_advertised_routes(parser, filename, content_type):
    assert parser.can_parse(ParseInput(content=b"x", filename=filename, content_type=content_type))


@pytest.mark.parametrize(
    "parser",
    [
        MarkdownMarkupEngine(),
        CsvSpreadsheetEngine(),
        JsonStructuredEngine(),
        AnyDocDocumentEngine(),
    ],
)
def test_can_parse_rejects_unrelated_input(parser):
    assert not parser.can_parse(
        ParseInput(content=b"x", filename="mystery.zzz", content_type="x/y")
    )


def test_can_parse_uses_normalized_content_type_parameters():
    # Content type with parameters is normalized before comparison.
    assert HtmlMarkupEngine().can_parse(
        ParseInput(content=b"x", content_type="text/html; charset=utf-8")
    )


def test_init_subclass_normalizes_suffix_and_content_type_declarations():
    class WeirdParser(HarborParserEngine[ParseInput, ParsedDocument]):
        parser_name: ClassVar[str] = "weird"
        # Mixed case, missing dots, surrounding whitespace, and an empty entry.
        suffixes: ClassVar[frozenset[str]] = frozenset({"FOO", ".Bar", " baz "})
        content_types: ClassVar[frozenset[str]] = frozenset(
            {"Application/X-Weird", "  ", "TEXT/Thing "}
        )

        def parse(self, input: ParseInput) -> ParsedDocument:  # pragma: no cover
            raise NotImplementedError

    assert WeirdParser.suffixes == frozenset({".foo", ".bar", ".baz"})
    assert WeirdParser.content_types == frozenset({"application/x-weird", "text/thing"})


def test_normalize_suffix_helper():
    assert normalize_suffix("TXT") == ".txt"
    assert normalize_suffix(".MD") == ".md"
    assert normalize_suffix("  Json ") == ".json"
    assert normalize_suffix("") == ""
