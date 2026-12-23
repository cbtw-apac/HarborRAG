"""The PDF family: refuses long or encrypted PDFs, then reads with its one engine."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import ClassVar

from harborrag_adapters.parsers.common.option_rules import (
    integer_from,
    or_null,
    require_permitted_options,
)
from harborrag_adapters.parsers.common.pages import (
    HarborPageEngine,
    HarborPageFamilyParser,
    PageReading,
)
from harborrag_adapters.parsers.errors import (
    EncryptedPdfError,
    MaxPagesExceededError,
    ParseError,
    ParserUnavailableError,
)

PDF_MAX_PAGES = 200
MIN_MAX_PAGES = 1
_PARSER_OPTION_RULES = {
    "min_content_chars": integer_from(0),
    "max_pages": or_null(integer_from(MIN_MAX_PAGES)),
}
_PDFIUM_LOCK = Lock()
"""PDFium keeps process-wide state, so two threads may not call it at once."""


@dataclass(frozen=True, slots=True)
class PDFParserConfig:
    """Text threshold and page limit of the PDF parser.

    Attributes:
        min_content_chars: Fewest characters an engine must read, 0 or more.
        max_pages: Most pages a PDF may have, at least ``MIN_MAX_PAGES``. None
            turns the check off.
    """

    min_content_chars: int = 20
    max_pages: int | None = PDF_MAX_PAGES

    def __post_init__(self) -> None:
        """Reject an option value outside its permitted type or range.

        Raises:
            ValueError: ``min_content_chars`` is not a non-negative integer, or
                ``max_pages`` is neither None nor an integer of at least
                ``MIN_MAX_PAGES``.
        """
        require_permitted_options(
            "PDF",
            {name: getattr(self, name) for name in _PARSER_OPTION_RULES},
            _PARSER_OPTION_RULES,
        )


class HarborPDFParser(HarborPageFamilyParser):
    """Read PDFs with one engine, after checking their page count.

    Args:
        engine: Engine that reads every PDF.
        config: Text threshold and page limit; the defaults when None.

    Attributes:
        parser_name: Parser family name.
        extensions: File suffixes the family reads.
        mime_types: Media types the family reads.
        config: Text threshold and page limit.
    """

    parser_name: ClassVar[str] = "pdf"
    extensions: frozenset[str] = frozenset({".pdf"})
    mime_types: frozenset[str] = frozenset({"application/pdf", "application/x-pdf"})

    def __init__(self, engine: HarborPageEngine, config: PDFParserConfig | None = None) -> None:
        super().__init__(engine)
        self.config = config or PDFParserConfig()

    def _read(self, data: bytes) -> PageReading:
        """Read a PDF within the page limit, and reject one with too little text."""
        check_pdf(data, max_pages=self.config.max_pages)
        reading = self.engine.read(data)
        content_chars = len(reading.content.strip())
        if content_chars < self.config.min_content_chars:
            raise ParseError(
                f"PDF engine {self.engine.name!r} read {content_chars} characters; "
                f"min_content_chars is {self.config.min_content_chars}"
            )
        return reading


def check_pdf(data: bytes, *, max_pages: int | None) -> None:
    """Refuse a PDF that needs a password or has more pages than allowed.

    A PDF that PDFium cannot open is left to the engine, which reports why.

    Args:
        data: The PDF file.
        max_pages: Most pages allowed. None turns the page check off.

    Raises:
        EncryptedPdfError: The PDF opens only with a password.
        MaxPagesExceededError: The PDF has more than ``max_pages`` pages.
        ParserUnavailableError: ``pypdfium2`` is not installed.
    """
    page_count = _page_count(data)
    if max_pages is not None and page_count is not None and page_count > max_pages:
        raise MaxPagesExceededError(page_count=page_count, max_pages=max_pages)


def _page_count(data: bytes) -> int | None:
    """Return the page count of a PDF, or None when PDFium cannot open it."""
    try:
        import pypdfium2
        import pypdfium2.raw as pdfium_raw
    except ImportError as error:
        raise ParserUnavailableError(
            "Counting PDF pages requires `pypdfium2`; install `harborrag-adapters[pdf]`."
        ) from error
    with _PDFIUM_LOCK:
        try:
            document = pypdfium2.PdfDocument(data)
        except pypdfium2.PdfiumError as error:
            if error.err_code == pdfium_raw.FPDF_ERR_PASSWORD:
                raise EncryptedPdfError("PDF is password-protected") from None
            return None
        try:
            return len(document)
        finally:
            document.close()
