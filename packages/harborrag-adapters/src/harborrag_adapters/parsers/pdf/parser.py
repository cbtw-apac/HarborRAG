"""The PDF family: refuses long or encrypted PDFs, then reads with its one engine."""

from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.pages import (
    HarborPageEngine,
    HarborPageFamilyParser,
    PageReading,
)
from harborrag_adapters.parsers.errors import ParseError
from harborrag_adapters.parsers.pdf.config import PDFParserConfig
from harborrag_adapters.parsers.pdf.page_limit import check_pdf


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
