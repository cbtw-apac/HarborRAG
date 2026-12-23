"""Failure and recovery tests for parser adapters.

The contract under test: corrupt, hostile, or unsupported inputs surface as the
documented :class:`ParseError` (or its :class:`UnsupportedFormatError` subclass)
rather than leaking raw library exceptions such as ``BadZipFile``, ``KeyError``,
``csv.Error``, ``json.JSONDecodeError``, or ``RecursionError``.
"""

from __future__ import annotations

import csv

import pytest
from harbor_test_builders import build_zip_bomb_bytes

from harborrag_adapters.parsers import HarborParserFactory
from harborrag_adapters.parsers.common.validation import open_guarded_zip
from harborrag_adapters.parsers.document.engines.docx.engine import DocxDocumentEngine
from harborrag_adapters.parsers.document.engines.epub.engine import EpubDocumentEngine
from harborrag_adapters.parsers.document.engines.odt.engine import OdtDocumentEngine
from harborrag_adapters.parsers.errors import (
    ParseError,
    PasswordProtectedError,
    UnsupportedFormatError,
)
from harborrag_adapters.parsers.image.engines.ocr.engine import OcrImageEngine
from harborrag_adapters.parsers.presentation.engines.python_pptx.engine import (
    PythonPptxPresentationEngine,
)
from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import ExcelSpreadsheetEngine
from harborrag_adapters.parsers.structured.engines.json.engine import JsonStructuredEngine
from harborrag_core.domain.parser import ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.blackbox]


@pytest.mark.parametrize(
    ("parser", "filename"),
    [
        (DocxDocumentEngine(), "broken.docx"),
        (PythonPptxPresentationEngine(), "broken.pptx"),
        (ExcelSpreadsheetEngine(), "broken.xlsx"),
        (EpubDocumentEngine(), "broken.epub"),
    ],
)
def test_non_zip_bytes_raise_parse_error(parser, filename):
    with pytest.raises(ParseError):
        parser.parse(ParseInput(content=b"not a zip file at all", filename=filename))


@pytest.mark.parametrize(
    ("parser", "filename"),
    [
        (DocxDocumentEngine(), "trunc.docx"),
        (PythonPptxPresentationEngine(), "trunc.pptx"),
        (ExcelSpreadsheetEngine(), "trunc.xlsx"),
        (EpubDocumentEngine(), "trunc.epub"),
    ],
)
def test_truncated_zip_local_header_raises_parse_error(parser, filename):
    truncated = b"PK\x03\x04" + b"\x00" * 8 + b"corrupt-and-incomplete"
    with pytest.raises(ParseError):
        parser.parse(ParseInput(content=truncated, filename=filename))


def test_corrupt_docx_does_not_leak_raw_badzipfile():
    import zipfile

    with pytest.raises(ParseError) as excinfo:
        DocxDocumentEngine().parse(ParseInput(content=b"not a zip", filename="x.docx"))
    assert not isinstance(excinfo.value, zipfile.BadZipFile)


def test_password_protected_docx_raises_typed_error():
    encrypted = (
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        + "EncryptionInfo".encode("utf-16-le")
        + "EncryptedPackage".encode("utf-16-le")
    )

    with pytest.raises(PasswordProtectedError):
        DocxDocumentEngine().parse(ParseInput(content=encrypted, filename="secret.docx"))


@pytest.mark.parametrize(
    ("parser", "format_name", "filename"),
    [
        (ExcelSpreadsheetEngine(), "XLSX", "secret.xlsx"),
        (PythonPptxPresentationEngine(), "PPTX", "secret.pptx"),
    ],
)
def test_password_protected_ooxml_raises_typed_error(parser, format_name, filename):
    """Encrypted XLSX/PPTX are OLE compound files with the same
    EncryptionInfo/EncryptedPackage streams as encrypted DOCX -- they must be
    identified the same way, not left to surface as an unidentified-container
    `ParseError` once the underlying library fails to open them as a zip."""
    encrypted = (
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        + "EncryptionInfo".encode("utf-16-le")
        + "EncryptedPackage".encode("utf-16-le")
    )

    with pytest.raises(PasswordProtectedError, match=format_name):
        parser.parse(ParseInput(content=encrypted, filename=filename))


def test_password_protected_odt_raises_typed_error(odt_bytes):
    import io
    import zipfile

    buffer = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(odt_bytes)) as source,
        zipfile.ZipFile(buffer, "w") as sink,
    ):
        for info in source.infolist():
            payload = source.read(info.filename)
            if info.filename == "META-INF/manifest.xml":
                payload = payload.replace(
                    b"</manifest:manifest>",
                    b"<manifest:encryption-data/></manifest:manifest>",
                    1,
                )
            sink.writestr(info, payload)

    with pytest.raises(PasswordProtectedError):
        OdtDocumentEngine().parse(ParseInput(content=buffer.getvalue(), filename="secret.odt"))


def test_invalid_json_raises_parse_error():
    with pytest.raises(ParseError, match="Invalid JSON"):
        JsonStructuredEngine().parse(ParseInput(content='{"unterminated": ', filename="bad.json"))


def test_deeply_nested_json_raises_parse_error():
    with pytest.raises(ParseError):
        JsonStructuredEngine().parse(ParseInput(content="[" * 10000, filename="bomb.json"))


def test_invalid_ndjson_line_raises_parse_error():
    with pytest.raises(ParseError):
        JsonStructuredEngine().parse(
            ParseInput(content='{"ok": 1}\nnot-json-here', filename="bad.ndjson")
        )


def test_csv_oversized_field_raises_parse_error():
    from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import CsvSpreadsheetEngine

    original_limit = csv.field_size_limit()
    try:
        csv.field_size_limit(16)
        oversized = "x" * 5000
        with pytest.raises(ParseError, match="Invalid CSV"):
            CsvSpreadsheetEngine().parse(
                ParseInput(content=f"col\n{oversized}", filename="big.csv")
            )
    finally:
        csv.field_size_limit(original_limit)


def test_open_guarded_zip_rejects_zip_bomb():
    with pytest.raises(ParseError):
        open_guarded_zip(build_zip_bomb_bytes())


def test_epub_missing_opf_member_raises_parse_error():
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        # Deliberately omit OEBPS/content.opf so archive.read() raises KeyError.

    with pytest.raises(ParseError, match="content.opf"):
        EpubDocumentEngine().parse(ParseInput(content=buffer.getvalue(), filename="x.epub"))


def test_epub_parse_of_zip_bomb_raises_parse_error(zip_bomb_bytes):
    with pytest.raises(ParseError):
        EpubDocumentEngine().parse(ParseInput(content=zip_bomb_bytes, filename="bomb.epub"))


def test_corrupt_image_bytes_raise_parse_error():
    with pytest.raises(ParseError):
        OcrImageEngine().parse(
            ParseInput(content=b"this is not a valid image", filename="broken.png")
        )


def test_image_oversized_pixel_count_raises_parse_error_before_decoding():
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), color="white").save(buffer, format="PNG")

    # max_pixels=50 rejects the 10x10=100 pixel image before OCR ever runs,
    # so this doesn't depend on a tesseract binary being installed.
    with pytest.raises(ParseError, match="max_pixels"):
        OcrImageEngine(max_pixels=50).parse(
            ParseInput(content=buffer.getvalue(), filename="big.png")
        )


def test_unknown_suffix_and_content_type_raise_unsupported_format():
    registry = HarborParserFactory().create_registry()
    with pytest.raises(UnsupportedFormatError, match="No parser family registered"):
        registry.parse(
            ParseInput(
                content=b"\x00\x01\x02",
                filename="mystery.zzz",
                content_type="application/x-unknown",
            )
        )


def test_unsupported_format_is_a_parse_error_subclass():
    assert issubclass(UnsupportedFormatError, ParseError)
