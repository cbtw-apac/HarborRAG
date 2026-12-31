"""Unit tests for Excel parser legacy .xls behavior."""

from __future__ import annotations

import io

import pytest

from harborrag_core.domain.parser import ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.graybox]


def _xls_bytes() -> bytes:
    import xlwt

    book = xlwt.Workbook()
    sheet = book.add_sheet("Data")
    for r, row in enumerate([["name", "score"], ["Ada", 42], ["Bob", 3.5]]):
        for c, value in enumerate(row):
            sheet.write(r, c, value)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_excel_parser_reads_legacy_xls() -> None:
    from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
        ExcelSpreadsheetEngine,
    )

    doc = ExcelSpreadsheetEngine().parse(ParseInput(content=_xls_bytes(), filename="legacy.xls"))
    assert "Data" in doc.content
    assert "Ada" in doc.content and "42" in doc.content
    assert doc.metadata["sheets"] == ["Data"]


def test_excel_parser_missing_dependency_raises_parse_error(monkeypatch) -> None:
    import builtins

    from harborrag_adapters.parsers.errors import ParseError
    from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
        ExcelSpreadsheetEngine,
    )

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "openpyxl":
            raise ImportError("no openpyxl")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ParseError, match="openpyxl"):
        ExcelSpreadsheetEngine().parse(ParseInput(content=b"PK\x03\x04", filename="x.xlsx"))


def test_excel_parser_wraps_xlsx_sheet_iteration_failure_as_parse_error(monkeypatch) -> None:
    """`load_workbook(read_only=True)` only reads headers eagerly; a malformed
    sheet fails later, during `iter_rows()`. That call used to sit outside
    `wrap_parse_errors`, so a corrupt-but-not-zip-bomb sheet leaked a raw
    library exception instead of the typed `ParseError` other engines raise."""
    from harborrag_adapters.parsers.errors import ParseError
    from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
        ExcelSpreadsheetEngine,
    )

    def _boom(*_args, **_kwargs):
        raise ValueError("corrupt sheet XML")

    monkeypatch.setattr(ExcelSpreadsheetEngine, "_cell_to_text", staticmethod(_boom))

    xlsx = _openxml_bytes()
    with pytest.raises(ParseError, match="openpyxl failed to parse input"):
        ExcelSpreadsheetEngine().parse(ParseInput(content=xlsx, filename="book.xlsx"))


def test_excel_parser_wraps_xls_sheet_iteration_failure_as_parse_error(monkeypatch) -> None:
    """`xlrd.open_workbook(on_demand=True)` defers per-sheet parsing to
    `sheet_by_index()`, called during iteration below the `with`, not during
    `open_workbook()` itself -- so a corrupt sheet must still be caught."""
    from harborrag_adapters.parsers.errors import ParseError
    from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
        ExcelSpreadsheetEngine,
    )

    def _boom(*_args, **_kwargs):
        raise ValueError("corrupt legacy sheet")

    monkeypatch.setattr(ExcelSpreadsheetEngine, "_xls_cell_to_text", staticmethod(_boom))

    with pytest.raises(ParseError, match="xlrd failed to parse input"):
        ExcelSpreadsheetEngine().parse(ParseInput(content=_xls_bytes(), filename="legacy.xls"))


def _openxml_bytes() -> bytes:
    import io

    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active.append(["header"])
    workbook.active.append(["value"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("filename", ["report.xls", "report.csv"])
def test_openxml_workbook_under_another_spreadsheet_name_is_read(filename: str) -> None:
    """The container decides the reader when the name disagrees with the bytes."""
    from harborrag_adapters.parsers.factory import HarborParserFactory

    registry = HarborParserFactory().create_registry()

    doc = registry.parse(
        ParseInput(
            content=_openxml_bytes(),
            filename=filename,
            content_type="application/vnd.ms-excel",
        )
    )

    assert doc.parser_name == "excel"
    assert doc.content == "Sheet: Sheet\nheader\nvalue"


@pytest.mark.parametrize("filename", ["notes.xlsx", "notes.xls"])
def test_excel_parser_keeps_a_cell_with_separators_in_one_cell(filename: str) -> None:
    """Tabs and line breaks delimit the rendered table, so a cell cannot hold them."""
    import xlwt
    from openpyxl import Workbook

    from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
        ExcelSpreadsheetEngine,
    )

    rows = [["id", "note"], ["1", "first\nsecond\tthird"]]
    buffer = io.BytesIO()
    if filename.endswith(".xlsx"):
        workbook = Workbook()
        for row in rows:
            workbook.active.append(row)
        workbook.save(buffer)
    else:
        legacy = xlwt.Workbook()
        sheet = legacy.add_sheet("Sheet")
        for row_index, row in enumerate(rows):
            for column_index, value in enumerate(row):
                sheet.write(row_index, column_index, value)
        legacy.save(buffer)

    document = ExcelSpreadsheetEngine().parse(
        ParseInput(content=buffer.getvalue(), filename=filename)
    )

    assert document.elements[0].content.splitlines() == ["id\tnote", "1\tfirst second third"]


def test_legacy_workbook_named_csv_fails_instead_of_losing_its_rows() -> None:
    """Decoding a binary workbook as CSV drops almost every row with only a warning."""
    from harborrag_adapters.parsers.errors import ParseError
    from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import CsvSpreadsheetEngine

    with pytest.raises(ParseError):
        CsvSpreadsheetEngine().parse(ParseInput(content=_xls_bytes(), filename="legacy.csv"))


def test_excel_parser_converts_xlrd_errors_on_corrupt_xls() -> None:
    """`xlrd.XLRDError` derives only from Exception, so it used to escape
    `wrap_parse_errors` and surface as an untyped crash instead of a rejection."""
    import xlrd

    from harborrag_adapters.parsers.errors import ParseError, PasswordProtectedError
    from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
        ExcelSpreadsheetEngine,
    )

    with pytest.raises(ParseError, match="xlrd failed to parse input") as caught:
        ExcelSpreadsheetEngine().parse(
            ParseInput(content=b"not a workbook at all", filename="bad.xls")
        )
    assert isinstance(caught.value.__cause__, xlrd.XLRDError)
    assert not isinstance(caught.value, PasswordProtectedError)


def test_excel_parser_reports_encrypted_xls_as_password_protected() -> None:
    import struct

    olefile = pytest.importorskip("olefile")
    from cfb_writer import build_compound_file

    from harborrag_adapters.parsers.errors import PasswordProtectedError
    from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
        ExcelSpreadsheetEngine,
    )

    with olefile.OleFileIO(io.BytesIO(_xls_bytes())) as ole:
        workbook = ole.openstream("Workbook").read()
    # Insert a FILEPASS record (0x002F) right after the leading BOF record.
    (bof_length,) = struct.unpack_from("<H", workbook, 2)
    cut = 4 + bof_length
    filepass = struct.pack("<HHHHH", 0x002F, 6, 0, 0x1234, 0x5678)
    encrypted = build_compound_file({"Workbook": workbook[:cut] + filepass + workbook[cut:]})

    with pytest.raises(PasswordProtectedError):
        ExcelSpreadsheetEngine().parse(ParseInput(content=encrypted, filename="secret.xls"))
