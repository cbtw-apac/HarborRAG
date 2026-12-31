"""Word, Excel, PowerPoint, OpenDocument and RTF files, read through the default registry."""

from __future__ import annotations

import io
import re
import struct
import zipfile
from collections.abc import Callable
from typing import Any

import pytest
from cfb_writer import build_compound_file
from harbor_test_builders import (
    build_docx_bytes,
    build_odt_bytes,
    build_pptx_bytes,
    build_xlsx_bytes,
)
from legacy_office_builders import PptSlide, build_doc_bytes, build_ppt_bytes

from harborrag_adapters.parsers import AnyDocSpreadsheetEngine, HarborParserFactory
from harborrag_adapters.parsers.common.validation import ParseResourceBudget
from harborrag_adapters.parsers.engines import anydoc as anydoc_engine
from harborrag_adapters.parsers.errors import (
    ParseError,
    ParserUnavailableError,
    PasswordProtectedError,
    UnsupportedFormatError,
)
from harborrag_core.domain.parser import ParsedDocument, ParseInput

pytestmark = pytest.mark.unit

_RTF = rb"{\rtf1\ansi Release checklist\par Freeze the branch\par}"


def _parse(content: bytes, filename: str | None, content_type: str | None = None) -> ParsedDocument:
    return (
        HarborParserFactory()
        .create_registry()
        .parse(ParseInput(content=content, filename=filename, content_type=content_type))
    )


def _name(value: object) -> str:
    """Name a test case by its text values, since files built here differ between runs."""
    return "file" if isinstance(value, bytes) else str(value)


def _elements(document: ParsedDocument) -> list[tuple[str, str]]:
    return [(element.type, element.content) for element in document.elements]


def _saved(document: Any) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _with_part(package: bytes, name: str, change: Callable[[bytes], bytes]) -> bytes:
    """Return the package with one of its parts changed."""
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(package)) as source,
        zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for item in source.infolist():
            data = source.read(item)
            target.writestr(item, change(data) if item.filename == name else data)
    return output.getvalue()


def _release_plan() -> Any:
    from docx import Document

    document = Document()
    document.add_heading("Release plan", level=1)
    document.add_paragraph("Freeze max_input_bytes before 2 * 3 days pass.")
    document.add_heading("Owners", level=2)
    document.add_paragraph("Collect the notes", style="List Number")
    document.add_paragraph("Tag the build", style="List Number")
    table = document.add_table(rows=2, cols=2)
    for index, text in enumerate(["Step", "Owner", "Build | sign", "Platform"]):
        table.cell(index // 2, index % 2).text = text
    return document


def _xls(rows: list[list[object]]) -> bytes:
    import xlwt

    book = xlwt.Workbook()
    sheet = book.add_sheet("Data")
    for row_index, row in enumerate(rows):
        for column_index, value in enumerate(row):
            sheet.write(row_index, column_index, value)
    return _saved(book)


def test_word_file_keeps_headings_lists_and_tables() -> None:
    document = _parse(_saved(_release_plan()), "plan.docx")

    assert _elements(document) == [
        ("heading", "Release plan"),
        ("paragraph", "Freeze max_input_bytes before 2 * 3 days pass."),
        ("heading", "Owners"),
        ("list", "1. Collect the notes\n2. Tag the build"),
        ("table", "Step\tOwner\nBuild | sign\tPlatform"),
    ]
    assert [element.metadata.get("level") for element in document.elements[:3]] == [1, None, 2]
    assert document.elements[0].id == "docx:0"
    assert (document.parser_name, document.metadata["filename"]) == ("docx", "plan.docx")


def _resume_with_contact_details_in_the_page_header() -> bytes:
    from docx import Document

    document = Document()
    first, second = document.sections[0], document.add_section()
    second.header.is_linked_to_previous = False
    for header in (first.header, second.header):
        header.paragraphs[0].text = "Alex Example"
        header.add_paragraph("alex_example@example.com\t+1 555 0100")
    first.footer.paragraphs[0].text = "1. References on request"
    document.add_heading("Summary", 1)
    document.add_paragraph("Six years of Python.")
    return _saved(document)


def test_word_page_header_and_footer_are_read_once_around_the_text() -> None:
    document = _parse(_resume_with_contact_details_in_the_page_header(), "resume.docx")

    assert _elements(document) == [
        ("paragraph", "Alex Example"),
        ("paragraph", "alex_example@example.com +1 555 0100"),
        ("heading", "Summary"),
        ("paragraph", "Six years of Python."),
        ("paragraph", "1. References on request"),
    ]


def test_text_boxes_in_a_word_page_header_are_read() -> None:
    box = (
        b"<w:p><w:r><w:t>Example Ltd</w:t></w:r><w:r><w:pict><w:txbxContent>"
        b"<w:p><w:r><w:t>Alex Example</w:t></w:r></w:p></w:txbxContent></w:pict></w:r></w:p></w:hdr>"
    )
    package = _with_part(
        _resume_with_contact_details_in_the_page_header(),
        "word/header1.xml",
        lambda xml: xml.replace(b"Alex Example", b"").replace(b"</w:hdr>", box),
    )
    package = _with_part(package, "word/header2.xml", lambda xml: xml.replace(b"Alex Example", b""))

    texts = [text for _, text in _elements(_parse(package, "resume.docx"))]

    assert texts[:3] == ["alex_example@example.com +1 555 0100", "Example Ltd", "Alex Example"]


def test_merged_cells_keep_their_text_once_and_later_cells_in_place() -> None:
    document = _release_plan()
    table = document.tables[0]
    table.cell(1, 0).merge(table.cell(1, 1)).text = "Whole row"

    parsed = _parse(_saved(document), "plan.docx")

    assert parsed.elements[-1].content == "Step\tOwner\nWhole row\t"


def test_workbook_names_each_sheet_above_its_table() -> None:
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "Budget"
    book.active.append(["Item", "Cost"])
    book.active.append(["Hosting", 5])
    book.create_sheet("Empty")
    book.create_sheet("Contacts").append(["Alex Example"])

    document = _parse(_saved(book), "book.xlsx")

    assert _elements(document) == [
        ("heading", "Budget"),
        ("table", "Item\tCost\nHosting\t5"),
        ("heading", "Contacts"),
        ("table", "Alex Example"),
    ]
    assert document.elements[1].metadata["header_rows"] == 1


@pytest.mark.parametrize("declared", ['ref="A1:XFD1048576"', 'ref="A1:B1048576"', 'ref="A1"'])
def test_a_wrong_sheet_size_in_the_file_does_not_change_its_rows(declared: str) -> None:
    """Exported workbooks often declare a whole sheet, whatever they hold."""
    workbook = _with_part(
        build_xlsx_bytes([["Story", "Goal"], ["S-1", "Onboard"]]),
        "xl/worksheets/sheet1.xml",
        lambda data: re.sub(rb'ref="[A-Z0-9:]+"', declared.encode(), data, count=1),
    )

    assert _elements(_parse(workbook, "data.xlsx")) == [("table", "Story\tGoal\nS-1\tOnboard")]


def test_a_sheet_over_the_row_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        AnyDocSpreadsheetEngine, "_budget", lambda _self: ParseResourceBudget(max_rows=2)
    )

    with pytest.raises(ParseError, match="row count exceeds parser limit 2"):
        _parse(build_xlsx_bytes([["a"], ["b"], ["c"]]), "rows.xlsx")


def test_a_workbook_holds_at_most_200000_cells() -> None:
    with pytest.raises(ParseError, match="cell count exceeds parser limit 200000"):
        _parse(build_xlsx_bytes([["x"] * 201] * 1000), "cells.xlsx")


def test_slides_keep_titles_tables_and_speaker_notes() -> None:
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Quarterly review"
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    for index, text in enumerate(["Team", "People", "Data", "14"]):
        table.cell(index // 2, index % 2).text = text
    slide.notes_slide.notes_text_frame.text = "Mention the third quarter"

    assert _elements(_parse(_saved(deck), "deck.pptx")) == [
        ("heading", "Quarterly review"),
        ("table", "Team\tPeople\nData\t14"),
        ("paragraph", "Mention the third quarter"),
    ]


@pytest.mark.parametrize(
    ("content", "filename", "content_type", "words"),
    [
        (build_doc_bytes("Tăng trưởng 😀 План\r"), "RUNBOOK.DOC", None, "Tăng trưởng 😀 План"),
        (build_doc_bytes("Template\r"), "letter.dot", "application/msword", "Template"),
        (build_doc_bytes("No name\r"), None, "application/msword", "No name"),
        (build_odt_bytes(["Open text"], heading="Title"), "notes.odt", None, "Open text"),
        (_RTF, "checklist.rtf", None, "Freeze the branch"),
        (_xls([["name", "score"], ["Alex Example", 42]]), "old.xls", None, "Alex Example"),
        (build_ppt_bytes([PptSlide("Roadmap", "Plan")]), "show.pps", None, "Roadmap"),
        (build_ppt_bytes([PptSlide("Roadmap")]), None, "application/vnd.ms-powerpoint", "Roadmap"),
    ],
    ids=_name,
)
def test_older_and_open_formats_are_read(
    content: bytes, filename: str | None, content_type: str | None, words: str
) -> None:
    assert words in _parse(content, filename, content_type).content


@pytest.mark.parametrize(
    ("content", "filename"),
    [
        (build_docx_bytes("Release checklist"), "saved.doc"),
        (_RTF, "saved.doc"),
        (build_doc_bytes("Release checklist\r"), "saved.docx"),
        (build_pptx_bytes("Release checklist"), "saved.ppt"),
        (build_xlsx_bytes([["Release checklist"]]), "saved.xls"),
    ],
    ids=_name,
)
def test_the_content_decides_the_format_when_the_name_is_wrong(
    content: bytes, filename: str
) -> None:
    assert "Release checklist" in _parse(content, filename).content


@pytest.mark.parametrize(
    "content",
    [build_xlsx_bytes([["header"], ["value"]]), _xls([["header"], ["value"]])],
    ids=["openxml", "binary"],
)
def test_a_workbook_named_csv_is_read_as_a_workbook(content: bytes) -> None:
    """Graph can report a CSV name with Excel's media type, and its rows are not text."""
    document = _parse(content, "report.csv", "application/vnd.ms-excel")

    assert document.parser_name == "excel"
    assert _elements(document) == [("table", "header\nvalue")]


@pytest.mark.parametrize("filename", ["notes.xlsx", "notes.xls"])
def test_a_cell_with_separators_stays_one_cell(filename: str) -> None:
    """Tabs and line breaks delimit the rendered table, so a cell cannot hold them."""
    rows: list[list[object]] = [["id", "note"], ["1", "first\nsecond\tthird"]]
    content = build_xlsx_bytes(rows) if filename.endswith("x") else _xls(rows)

    document = _parse(content, filename)

    assert _elements(document) == [("table", "id\tnote\n1\tfirst second third")]


def _encrypted_xls() -> bytes:
    """Build a workbook stream whose second record says the rest is encrypted."""
    beginning = struct.pack("<HHHHHHII", 0x0809, 16, 0x0600, 0x0005, 0, 0, 0, 0)
    file_pass = struct.pack("<HHHHH", 0x002F, 6, 0, 0x1234, 0x5678)
    return build_compound_file({"Workbook": beginning + file_pass + b"\0" * 5_000})


def _encrypted_odt() -> bytes:
    return _with_part(
        build_odt_bytes(["Secret"]),
        "META-INF/manifest.xml",
        lambda data: data.replace(
            b"</manifest:manifest>", b"<manifest:encryption-data/></manifest:manifest>"
        ),
    )


def _zip_encrypted_docx() -> bytes:
    """Set the encryption bit of every member, as password-protecting ZIP tools do."""
    data = bytearray(build_docx_bytes("Secret"))
    for signature, flags in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        for match in re.finditer(re.escape(signature), bytes(data)):
            data[match.start() + flags] |= 1
    return bytes(data)


_ENCRYPTED_PACKAGE = build_compound_file(
    {"EncryptionInfo": b"\x04\x00", "EncryptedPackage": b"\x00"}
)


@pytest.mark.parametrize(
    ("content", "filename"),
    [
        (_ENCRYPTED_PACKAGE, "secret.docx"),
        (_ENCRYPTED_PACKAGE, "secret.doc"),
        (_ENCRYPTED_PACKAGE, "secret.xlsx"),
        (_ENCRYPTED_PACKAGE, "secret.pptx"),
        (_zip_encrypted_docx(), "secret.docx"),
        (_encrypted_odt(), "secret.odt"),
        (_encrypted_xls(), "secret.xls"),
        (build_doc_bytes("Secret\r", encrypted=True), "secret.doc"),
        (build_ppt_bytes([PptSlide("Secret")], encryption="token"), "secret.ppt"),
    ],
    ids=_name,
)
def test_a_password_protected_file_says_so(content: bytes, filename: str) -> None:
    with pytest.raises(PasswordProtectedError, match="password-protected"):
        _parse(content, filename)


@pytest.mark.parametrize(
    ("content", "filename"),
    [
        (b"<html><body>Hello</body></html>", "page.doc"),
        (b"MIME-Version: 1.0\r\nContent-Type: multipart/related", "archive.doc"),
        (b"%PDF-1.7\n", "scan.docx"),
        (build_pptx_bytes("Slides"), "slides.docx"),
        (build_doc_bytes("Text\r"), "text.ppt"),
        (b"plain bytes", "notes.xlsx"),
    ],
    ids=_name,
)
def test_content_of_another_kind_is_unsupported(content: bytes, filename: str) -> None:
    with pytest.raises(UnsupportedFormatError):
        _parse(content, filename)


@pytest.mark.parametrize(
    ("content", "filename"),
    [
        (build_docx_bytes("Text")[:900], "cut.docx"),
        (build_doc_bytes("Text\r")[:1536], "cut.doc"),
        (build_ppt_bytes([PptSlide("Text")])[:2048], "cut.ppt"),
        (_xls([["Text"]])[:1024], "cut.xls"),
        (
            _with_part(build_docx_bytes("Text"), "word/document.xml", lambda _data: b"<w:document"),
            "broken.docx",
        ),
    ],
    ids=_name,
)
def test_a_damaged_file_is_refused(content: bytes, filename: str) -> None:
    with pytest.raises(ParseError):
        _parse(content, filename)


def test_an_error_names_no_part_of_the_file() -> None:
    package = _with_part(
        build_docx_bytes("Alex Example"), "word/document.xml", lambda _data: b"<w:document"
    )

    with pytest.raises(ParseError, match="anydoc failed to parse input: MalformedError") as raised:
        _parse(package, "alex-example.docx")

    assert "document.xml" not in str(raised.value)
    assert "alex" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_a_missing_library_is_not_the_files_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(anydoc_engine, "find_spec", lambda _name: None)

    with pytest.raises(ParserUnavailableError, match=r"harborrag-adapters\[parsers\]"):
        _parse(build_docx_bytes("Text"), "plan.docx")


@pytest.mark.parametrize(
    ("filename", "content_type"), [("graph.dot", "text/plain"), ("messages.pot", "text/plain")]
)
def test_a_text_file_with_an_office_template_suffix_stays_text(
    filename: str, content_type: str
) -> None:
    """A Graphviz graph or a gettext template is not an Office file."""
    assert "digraph" in _parse(b"digraph { a -> b }\n", filename, content_type).content
