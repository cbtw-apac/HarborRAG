"""Refuse a PDF with a password or too many pages before an engine spends time on it."""

from __future__ import annotations

from threading import Lock

from harborrag_adapters.parsers.errors import (
    EncryptedPdfError,
    MaxPagesExceededError,
    ParserUnavailableError,
)

_PDFIUM_LOCK = Lock()
"""PDFium keeps process-wide state, so two threads may not call it at once."""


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
