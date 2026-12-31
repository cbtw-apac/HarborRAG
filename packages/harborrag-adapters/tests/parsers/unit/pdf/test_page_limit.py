"""A PDF that is too long or needs a password is refused before any engine reads it."""

from __future__ import annotations

import base64
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pypdfium2
import pytest

from harborrag_adapters.parsers.errors import (
    EncryptedPdfError,
    MaxPagesExceededError,
    ParserUnavailableError,
)
from harborrag_adapters.parsers.pdf.config import PDFParserConfig
from harborrag_adapters.parsers.pdf.page_limit import check_pdf

pytestmark = [pytest.mark.unit, pytest.mark.graybox]


def _pdf(pages: int) -> bytes:
    document = pypdfium2.PdfDocument.new()
    for _ in range(pages):
        document.new_page(612, 792)
    buffer = BytesIO()
    document.save(buffer)
    document.close()
    return buffer.getvalue()


def test_the_default_limit_is_200_pages() -> None:
    limit = PDFParserConfig().max_pages

    check_pdf(_pdf(200), max_pages=limit)
    with pytest.raises(MaxPagesExceededError) as raised:
        check_pdf(_pdf(201), max_pages=limit)

    assert (raised.value.page_count, raised.value.max_pages) == (201, 200)
    assert str(raised.value) == "Document has 201 pages, exceeds configured max_pages 200."


def test_no_limit_accepts_any_page_count() -> None:
    check_pdf(_pdf(201), max_pages=None)


def test_an_unreadable_pdf_is_left_to_the_engine() -> None:
    check_pdf(b"%PDF-1.7 broken", max_pages=1)


@pytest.mark.parametrize("max_pages", [200, None])
def test_a_pdf_that_needs_a_password_is_refused(max_pages: int | None) -> None:
    with pytest.raises(EncryptedPdfError):
        check_pdf(PASSWORD_PDF, max_pages=max_pages)


def test_a_worker_without_pypdfium2_is_reported_as_not_set_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pypdfium2", None)

    with pytest.raises(ParserUnavailableError, match=r"harborrag-adapters\[pdf\]"):
        check_pdf(_PDF_HEADER, max_pages=200)


def test_pdfs_are_counted_from_several_threads_at_once() -> None:
    data = _pdf(3)

    def refused(_index: int) -> bool:
        try:
            check_pdf(data, max_pages=2)
        except MaxPagesExceededError:
            return True
        return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(refused, range(200)))


_PDF_HEADER = b"%PDF-1.7"
PASSWORD_PDF = zlib.decompress(
    base64.b85decode(
        "c-pN}O>Yx15WV|X%q2(a@3Aeda-eM_1gKG3xS$@qYdZu*yVb^#TK*&l{sH_ECJU4m;mCSz*>B!^wr9LpU#(uq3(X"
        "eazJK}3BnTMVPpoMeUynmNc6o#bmGe@y!FNlxT(aD!6GzRscTW!)_&RR$f$_`X*jJE@zuu(-d;mkl4cyP9`b>HmY"
        "upc8_R|AS-kX`g{BtkHH~BCe$Bq;fAv%AX(=NUo9%)-~A*Sxs>Ayc&kC_hkx3`^nzXwI8pc#LY`)&OQQh5@BQNaX"
        "sDo}W}+gHj8zpb%PaZHTgKx2)P&X<7E#uy8hEMn=j?ySwS^T|YqCgg<PSnN!vTq|5KDf`Z37bvm(9W<&{Sw$Dy5O"
        "i{_Q#OZ~&^VPadmEH*i^(>V#QJC?8X;(nrIaY7@bmIKj=3-a$i(vpXsxzT;2D#2`6<%>!E89gr1a+)x-(48wRMcU"
        "eIBR0-tInUItt$mLj^q*fWPX?0P@%TiVD`CK}3y`2CI!$+UcN$)-)3uDQdK&W~kBCwLqmUDwM=RLe%nqSkObc?z{"
        "2np@RMWQVunabxNplhAkG?H!Jo79xThQ"
    )
)
"""One blank page that opens only with a password, made with pypdf."""
