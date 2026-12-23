"""PDFs and images: one engine reads each file, after the family checked it."""

from __future__ import annotations

import logging
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import ClassVar

import pypdfium2
import pytest
from PIL import Image

from harborrag_adapters.parsers import (
    HarborImageParser,
    HarborPageEngine,
    HarborPDFParser,
    ImageParserConfig,
    ParseRequest,
    PDFParserConfig,
)
from harborrag_adapters.parsers.common import pages
from harborrag_adapters.parsers.common.pages import HarborPageFamilyParser, PageReading
from harborrag_adapters.parsers.common.utils import PARSER_LOGGER_NAME
from harborrag_adapters.parsers.errors import (
    MaxPagesExceededError,
    MaxPixelsExceededError,
    ParseError,
    ParserUnavailableError,
    UnsupportedParserEngineError,
)
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParseInput

pytestmark = pytest.mark.unit

TEXT = "Rollback the deployment before draining the queue."

type Family = Callable[[HarborPageEngine], HarborPageFamilyParser]


class _RecordingEngine(HarborPageEngine):
    """Returns a fixed reading, or raises, and keeps the bytes it was given."""

    name: ClassVar[str] = "recording"

    def __init__(self, text: str = TEXT, error: Exception | None = None) -> None:
        self._text = text
        self._error = error
        self.read_files: list[bytes] = []

    def read(self, data: bytes) -> PageReading:
        self.read_files.append(data)
        if self._error is not None:
            raise self._error
        return PageReading(
            content=self._text,
            elements=[DocumentElement(id="page:1:0", type="paragraph", content=self._text)],
            metadata={"page_count": 1},
        )


def _pdf(page_count: int = 1) -> bytes:
    document = pypdfium2.PdfDocument.new()
    for _ in range(page_count):
        document.new_page(612, 792)
    buffer = BytesIO()
    document.save(buffer)
    document.close()
    return buffer.getvalue()


def _png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (10, 10), color="white").save(buffer, format="PNG")
    return buffer.getvalue()


FAMILIES = pytest.mark.parametrize(
    ("family", "data", "filename"),
    [
        pytest.param(HarborPDFParser, _pdf(), "report.pdf", id="pdf"),
        pytest.param(HarborImageParser, _png(), "scan.png", id="image"),
    ],
)


@FAMILIES
def test_parse_input_stores_what_the_engine_read(
    family: Family, data: bytes, filename: str, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _RecordingEngine()

    with caplog.at_level(logging.INFO, logger=PARSER_LOGGER_NAME):
        document = family(engine).parse_input(ParseInput(content=data, filename=filename))

    assert engine.read_files == [data]
    assert document.content == TEXT
    assert [element.content for element in document.elements] == [TEXT]
    assert document.metadata["page_engine"] == "recording"
    assert document.metadata["page_count"] == 1
    assert "engine=recording" in caplog.text
    assert filename not in caplog.text


@FAMILIES
def test_a_zero_byte_file_is_empty_and_never_reaches_the_engine(
    family: Family, data: bytes, filename: str
) -> None:
    engine = _RecordingEngine()

    document = family(engine).parse_input(ParseInput(content=b"", filename=filename))

    assert (document.content, document.elements, engine.read_files) == ("", [], [])


@FAMILIES
def test_a_file_above_the_size_ceiling_never_reaches_the_engine(
    family: Family, data: bytes, filename: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_data: bytes) -> bytes:
        raise ParseError("Input size 999999999 exceeds max_input_bytes 0")

    monkeypatch.setattr(pages, "guard_input_size", refuse)
    engine = _RecordingEngine()

    with pytest.raises(ParseError, match="max_input_bytes"):
        family(engine).parse_input(ParseInput(content=data, filename=filename))

    assert engine.read_files == []


@FAMILIES
def test_an_engine_failure_names_its_class_and_not_the_file(
    family: Family, data: bytes, filename: str, caplog: pytest.LogCaptureFixture
) -> None:
    error = FileNotFoundError(2, "No such file or directory", "/srv/uploads/Alex_Example_CV.pdf")

    with (
        caplog.at_level(logging.DEBUG, logger=PARSER_LOGGER_NAME),
        pytest.raises(ParseError) as raised,
    ):
        family(_RecordingEngine(error=error)).parse_input(
            ParseInput(content=data, filename=filename)
        )

    assert str(raised.value).endswith("failed to parse input: FileNotFoundError")
    assert "Alex_Example" not in caplog.text


@FAMILIES
def test_an_engine_that_is_not_set_up_is_not_reported_as_a_bad_file(
    family: Family, data: bytes, filename: str
) -> None:
    engine = _RecordingEngine(error=ParserUnavailableError("the reader is not installed"))

    with pytest.raises(ParserUnavailableError) as raised:
        family(engine).parse_input(ParseInput(content=data, filename=filename))

    assert not isinstance(raised.value, ParseError)


@FAMILIES
@pytest.mark.asyncio
async def test_a_request_is_read_like_a_direct_input(
    family: Family, data: bytes, filename: str
) -> None:
    request = ParseRequest(
        source_uri=f"memory://{filename}",
        filename=filename,
        options={"content": data, "metadata": {"tenant": "acme"}},
    )

    result = await family(_RecordingEngine()).parse(request)

    assert (result.text, result.engine_name) == (TEXT, "recording")
    assert result.metadata["tenant"] == "acme"


@FAMILIES
@pytest.mark.asyncio
async def test_a_request_for_another_engine_is_refused(
    family: Family, data: bytes, filename: str
) -> None:
    request = ParseRequest(
        source_uri=f"memory://{filename}", engine="another", options={"content": data}
    )

    with pytest.raises(UnsupportedParserEngineError):
        await family(_RecordingEngine()).parse(request)


@pytest.mark.parametrize(
    ("filename", "mime_type", "expected"),
    [
        ("report.PDF", None, True),
        ("report.bin", "application/pdf; charset=binary", True),
        ("report.bin", "APPLICATION/X-PDF", True),
        ("report.bin", "", False),
        ("report.txt", "text/plain", False),
    ],
)
def test_supports_matches_suffix_or_normalized_mime_type(
    filename: str, mime_type: str | None, expected: bool
) -> None:
    assert HarborPDFParser(_RecordingEngine()).supports(Path(filename), mime_type) is expected


def test_a_pdf_with_too_little_text_is_rejected_with_the_limit() -> None:
    parser = HarborPDFParser(_RecordingEngine(text=" tiny "), PDFParserConfig(min_content_chars=5))

    with pytest.raises(ParseError, match="'recording' read 4 characters; min_content_chars is 5"):
        parser.parse_input(ParseInput(content=_pdf(), filename="report.pdf"))


def test_a_pdf_above_the_page_limit_never_reaches_the_engine() -> None:
    engine = _RecordingEngine()
    parser = HarborPDFParser(engine, PDFParserConfig(max_pages=1))

    with pytest.raises(MaxPagesExceededError):
        parser.parse_input(ParseInput(content=_pdf(2), filename="report.pdf"))

    assert engine.read_files == []


def test_an_image_without_text_is_an_empty_document() -> None:
    document = HarborImageParser(_RecordingEngine(text="")).parse_input(
        ParseInput(content=_png(), filename="photo.png")
    )

    assert document.content == ""


def test_an_image_above_the_pixel_limit_never_reaches_the_engine() -> None:
    engine = _RecordingEngine()
    parser = HarborImageParser(engine, ImageParserConfig(max_pixels=50))

    with pytest.raises(MaxPixelsExceededError):
        parser.parse_input(ParseInput(content=_png(), filename="scan.png"))

    assert engine.read_files == []


def test_images_switched_off_give_an_empty_document_without_the_engine() -> None:
    engine = _RecordingEngine()
    parser = HarborImageParser(engine, ImageParserConfig(enabled=False))

    document = parser.parse_input(ParseInput(content=_png(), filename="scan.png"))

    assert (document.content, engine.read_files) == ("", [])
