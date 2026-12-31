"""Parser and page engine constructors that a YAML parser catalog can name.

A parser's or engine's option class owns the checks on its setting values.
Those checks need no installed parser library, so the catalog loader runs them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from typing import Any

from harborrag_adapters.parsers import (
    CsvSpreadsheetEngine,
    DocxDocumentEngine,
    EpubDocumentEngine,
    ExcelSpreadsheetEngine,
    HarborDocumentParser,
    HarborImageParser,
    HarborMarkupParser,
    HarborPageEngine,
    HarborParser,
    HarborPDFParser,
    HarborPresentationParser,
    HarborSpreadsheetParser,
    HarborStructuredParser,
    HarborTextParser,
    HtmlMarkupEngine,
    ImageParserConfig,
    JsonStructuredEngine,
    LiteParseImageConfig,
    LiteParseImageEngine,
    LiteParsePDFConfig,
    LiteParsePDFEngine,
    MarkdownMarkupEngine,
    OcrServerConfig,
    OcrServerEngine,
    PDFParserConfig,
    PlainTextEngine,
    PythonPptxPresentationEngine,
)

type ParserFactory = Callable[..., HarborParser]
type SettingsCheck = Callable[[Mapping[str, Any]], None]


def _document_parser(engine: object) -> HarborDocumentParser:
    return HarborDocumentParser((engine,))  # type: ignore[arg-type]


def _spreadsheet_parser(engine: object) -> HarborSpreadsheetParser:
    return HarborSpreadsheetParser((engine,))  # type: ignore[arg-type]


def _presentation_parser(engine: object) -> HarborPresentationParser:
    return HarborPresentationParser((engine,))  # type: ignore[arg-type]


def _markup_parser(engine: object) -> HarborMarkupParser:
    return HarborMarkupParser((engine,))  # type: ignore[arg-type]


def _structured_parser(engine: object) -> HarborStructuredParser:
    return HarborStructuredParser((engine,))  # type: ignore[arg-type]


def _text_parser(engine: object) -> HarborTextParser:
    return HarborTextParser((engine,))  # type: ignore[arg-type]


def _csv_factory(**settings: Any) -> HarborSpreadsheetParser:
    return _spreadsheet_parser(CsvSpreadsheetEngine(**settings))


def _docx_factory(**settings: Any) -> HarborDocumentParser:
    return _document_parser(DocxDocumentEngine(**settings))


def _epub_factory(**settings: Any) -> HarborDocumentParser:
    return _document_parser(EpubDocumentEngine(**settings))


def _excel_factory(**settings: Any) -> HarborSpreadsheetParser:
    return _spreadsheet_parser(ExcelSpreadsheetEngine(**settings))


def _html_factory(**settings: Any) -> HarborMarkupParser:
    return _markup_parser(HtmlMarkupEngine(**settings))


def _markdown_factory(**settings: Any) -> HarborMarkupParser:
    return _markup_parser(MarkdownMarkupEngine(**settings))


def _pptx_factory(**settings: Any) -> HarborPresentationParser:
    return _presentation_parser(PythonPptxPresentationEngine(**settings))


def _json_factory(**settings: Any) -> HarborStructuredParser:
    return _structured_parser(JsonStructuredEngine(**settings))


def _text_factory(**settings: Any) -> HarborTextParser:
    return _text_parser(PlainTextEngine(**settings))


def _image_factory(*, engine: HarborPageEngine, **settings: Any) -> HarborImageParser:
    return HarborImageParser(engine, ImageParserConfig(**settings))


def _pdf_factory(*, engine: HarborPageEngine, **settings: Any) -> HarborPDFParser:
    return HarborPDFParser(engine, PDFParserConfig(**settings))


def _check_image_settings(settings: Mapping[str, Any]) -> None:
    """Build the image parser's options, which check the values given."""
    ImageParserConfig(**settings)


def _check_pdf_settings(settings: Mapping[str, Any]) -> None:
    """Build the PDF parser's options, which check the values given."""
    PDFParserConfig(**settings)


_PARSER_FACTORIES: Mapping[str, ParserFactory] = {
    "csv": _csv_factory,
    "docx": _docx_factory,
    "epub": _epub_factory,
    "excel": _excel_factory,
    "html": _html_factory,
    "image": _image_factory,
    "json": _json_factory,
    "markdown": _markdown_factory,
    "pdf": _pdf_factory,
    "pptx": _pptx_factory,
    "text": _text_factory,
}


@dataclass(frozen=True, slots=True)
class PageEngineSpec:
    """How to build one page engine from YAML settings.

    Attributes:
        engine: Engine constructor, taking an ``options`` instance.
        options: Dataclass of the engine's settings, which checks their values.
    """

    engine: Callable[[Any], HarborPageEngine]
    options: type[Any]

    def setting_names(self) -> set[str]:
        """Return the YAML setting names this engine accepts."""
        return {item.name for item in fields(self.options)} - _PYTHON_ONLY_SETTINGS

    def check_settings(self, settings: Mapping[str, Any]) -> None:
        """Run the engine's own value checks on YAML settings without building it.

        Args:
            settings: Engine option names and their YAML values.

        Raises:
            TypeError: A setting has a type the engine's options cannot check.
            ValueError: The engine's options reject a setting's value.
        """
        self.options(**settings)

    def build(self, settings: Mapping[str, Any]) -> HarborPageEngine:
        """Construct the engine and its typed options from YAML settings."""
        return self.engine(self.options(**settings))


_PYTHON_ONLY_SETTINGS = frozenset({"parser"})
"""Options that take a Python object, which YAML cannot hold."""

_PARSER_SETTING_NAMES: Mapping[str, frozenset[str]] = {
    "image": frozenset(item.name for item in fields(ImageParserConfig)),
    "pdf": frozenset(item.name for item in fields(PDFParserConfig)),
}
_PARSER_FAMILIES: Mapping[str, str] = {
    "csv": HarborSpreadsheetParser.parser_name,
    "docx": HarborDocumentParser.parser_name,
    "epub": HarborDocumentParser.parser_name,
    "excel": HarborSpreadsheetParser.parser_name,
    "html": HarborMarkupParser.parser_name,
    "image": HarborImageParser.parser_name,
    "json": HarborStructuredParser.parser_name,
    "markdown": HarborMarkupParser.parser_name,
    "pdf": HarborPDFParser.parser_name,
    "pptx": HarborPresentationParser.parser_name,
    "text": HarborTextParser.parser_name,
}
_PARSER_SETTING_CHECKS: Mapping[str, SettingsCheck] = {
    "image": _check_image_settings,
    "pdf": _check_pdf_settings,
}
_OCR_SERVER = PageEngineSpec(OcrServerEngine, OcrServerConfig)
_PAGE_ENGINES: Mapping[str, Mapping[str, PageEngineSpec]] = {
    "image": {
        "liteparse": PageEngineSpec(LiteParseImageEngine, LiteParseImageConfig),
        "ocr-server": _OCR_SERVER,
    },
    "pdf": {
        "liteparse": PageEngineSpec(LiteParsePDFEngine, LiteParsePDFConfig),
        "ocr-server": _OCR_SERVER,
    },
}


def parser_factory(parser: str) -> ParserFactory | None:
    """Return a parser constructor by stable parser name."""
    return _PARSER_FACTORIES.get(parser)


def parser_setting_names(parser: str) -> frozenset[str]:
    """Return YAML settings accepted by a parser constructor."""
    return _PARSER_SETTING_NAMES.get(parser, frozenset())


def parser_family(parser: str) -> str:
    """Return the name of the parser family a supported parser type configures."""
    return _PARSER_FAMILIES[parser]


def check_parser_settings(parser: str, settings: Mapping[str, Any]) -> None:
    """Run the parser's own value checks on YAML settings without building it.

    Args:
        parser: Stable parser type, such as ``pdf`` or ``image``.
        settings: Parser setting names and their YAML values.

    Raises:
        TypeError: A setting has a type the parser's options cannot check.
        ValueError: The parser's options reject a setting's value.
    """
    check = _PARSER_SETTING_CHECKS.get(parser)
    if check is not None:
        check(settings)


def supported_parser_names() -> list[str]:
    """Return configurable parser names in stable display order."""
    return sorted(_PARSER_FACTORIES)


def reads_pages(parser: str) -> bool:
    """Return whether a parser type reads its files with a configurable page engine."""
    return parser in _PAGE_ENGINES


def page_engine_spec(parser: str, backend: str) -> PageEngineSpec | None:
    """Return how to build an engine of a parser type, or None when it has no such engine."""
    return _PAGE_ENGINES.get(parser, {}).get(backend)


def supported_page_engine_names(parser: str) -> list[str]:
    """Return the engine names a parser type accepts, in alphabetical order."""
    return sorted(_PAGE_ENGINES.get(parser, {}))
