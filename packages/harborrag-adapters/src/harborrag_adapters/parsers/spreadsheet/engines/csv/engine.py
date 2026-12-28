from __future__ import annotations

import csv
import re
from codecs import BOM_UTF8
from itertools import islice
from typing import ClassVar

from harborrag_adapters.parsers.common.legacy_office import ContainerKind, sniff_container
from harborrag_adapters.parsers.common.limits import SPREADSHEET_MAX_ROWS
from harborrag_adapters.parsers.common.resources import (
    parse_input_suffix,
    read_parse_input_bytes,
)
from harborrag_adapters.parsers.common.utils import (
    get_parser_logger,
    input_label,
    parser_log_extra,
)
from harborrag_adapters.parsers.common.validation import (
    ParseResourceBudget,
    guard_input_size,
)
from harborrag_adapters.parsers.errors import ParseError, TextDecodingError
from harborrag_adapters.parsers.spreadsheet.base import HarborSpreadsheetEngine, single_line_cell
from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
    ExcelSpreadsheetEngine,
)
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParsedDocument, ParseInput

parser_logger = get_parser_logger("csv")

_DELIMITERS = ",;\t|"
_WORKBOOK_CONTAINERS = frozenset({ContainerKind.ZIP, ContainerKind.OLE})
_WINDOWS_1252_WARNING = "input is not UTF-8; read the rows that are not valid UTF-8 as Windows-1252"
_WESTERN_ACCENTS = (
    "\u00c0-\u00cf\u00d1-\u00d6\u00d8-\u00dc\u00df-\u00ef\u00f1-\u00f6\u00f8-\u00fc\u0152\u0153"
)
_WESTERN_SYMBOLS = (
    "\u00a0\u00a1\u00a3\u00a7\u00a9\u00aa\u00ab\u00ae\u00b0-\u00b3\u00b5\u00b7\u00ba\u00bb\u00bd\u00bf\u00d7"
    "\u2013\u2014\u2018-\u201a\u201c-\u201e\u2022\u2026\u20ac\u2122"
)
_NOT_WESTERN = re.compile(
    f"[^\\x00-\\x7f{_WESTERN_ACCENTS}{_WESTERN_SYMBOLS}]"
    f"|[{_WESTERN_ACCENTS}]{{3}}"
    f"|[\u00a3\u00b2\u00b3](?=[a-z{_WESTERN_ACCENTS}])"
    f"|(?<=[A-Za-z{_WESTERN_ACCENTS}])[\u00a1\u00a3\u00bf\u20ac]"
    "|(?<=[a-z\u00df-\u00ff])[\u00c0-\u00de]"
)
"""Text a western file rarely holds, but another code page read as Windows-1252 often does.

In order: letters and symbols of other languages, three accents in a row as Cyrillic and
Greek give, symbols inside a word where Polish has a letter, and a capital after a small
letter, which is also how UTF-8 cut inside a letter reads.
"""
_MAX_NOT_WESTERN_SHARE = 0.1
_BEYOND_ASCII = bytes(range(0x80, 0x100))


def _header_dialect(lines: list[str], *, tsv: bool) -> type[csv.Dialect]:
    """Pick the delimiter from the header when sniffing the whole sample fails.

    The sniffer needs every sampled row to agree, so a single short row defeats
    it. Defaulting to a comma then read a ``;`` or ``|`` file as one column:
    every row had the same width and the short row was never noticed. The
    header is the row the others are measured against, so the candidate that
    splits it into the most fields is the file's delimiter. Splitting with the
    csv reader, not counting characters, ignores delimiters inside quotes such
    as the comma in ``"First, Name";Amount``.
    """

    header = next((line for line in lines if line.strip()), "")
    widths = {
        delimiter: len(next(csv.reader([header], delimiter=delimiter), []))
        for delimiter in _DELIMITERS
    }
    preferred = "\t" if tsv else ","
    delimiter = max(widths, key=lambda candidate: (widths[candidate], candidate == preferred))
    if widths[delimiter] < 2:
        return csv.excel_tab if tsv else csv.excel

    class HeaderDialect(csv.excel):
        pass

    HeaderDialect.delimiter = delimiter
    return HeaderDialect


def _file_dialect(lines: list[str], *, tsv: bool) -> type[csv.Dialect]:
    """Sniff the dialect from the start of the file, or fall back to its header.

    The sniffer turns quote escaping off when its sample holds no escaped quote.
    Later rows can still hold one, so escaping is always turned back on.
    """

    try:
        dialect = csv.Sniffer().sniff("".join(lines)[:4096], delimiters=_DELIMITERS)
    except csv.Error:
        return _header_dialect(lines, tsv=tsv)
    dialect.doublequote = True
    return dialect


def _count_beyond_ascii(data: bytes) -> int:
    """Count the bytes that are not ASCII."""

    return len(data) - len(data.translate(None, _BEYOND_ASCII))


def _is_windows_1252(data: bytes) -> bool:
    """Whether the bytes beyond ASCII read as Western European Windows-1252 text.

    Excel's plain CSV format writes this code page in the West. Every byte string
    decodes to something in it, so the text has to look western too. Damaged UTF-8
    and other code pages do not, and reading those would index the wrong letters.
    """

    utf8 = data.decode("utf-8", "ignore").encode()
    if data.startswith(BOM_UTF8) or utf8 == data:
        return False
    beyond_ascii = _count_beyond_ascii(data)
    if _count_beyond_ascii(utf8) * 2 > beyond_ascii:
        return False
    try:
        text = data.decode("cp1252")
    except UnicodeDecodeError:
        return False
    allowed = int(beyond_ascii * _MAX_NOT_WESTERN_SHARE)
    return next(islice(_NOT_WESTERN.finditer(text), allowed, None), None) is None


class CsvSpreadsheetEngine(HarborSpreadsheetEngine):
    """Render CSV and TSV inputs as tab-separated table text."""

    parser_name: ClassVar[str] = "csv"
    parser_engine: ClassVar[str] = "python/csv"
    parser_version: ClassVar[str | None] = "1.1.0"
    suffixes: ClassVar[frozenset[str]] = frozenset({"csv", "tsv"})
    content_types: ClassVar[frozenset[str]] = frozenset({"text/csv", "text/tab-separated-values"})

    def parse(self, input: ParseInput) -> ParsedDocument:
        """Sniff the dialect when possible and emit a single table element.

        A workbook saved under a CSV name goes to the Excel engine, because its
        binary rows would be dropped as undecodable text.
        """

        parse_input = self.coerce_input(input)
        parser_logger.debug(
            "Extracting CSV text from %s",
            input_label(parse_input),
            extra=parser_log_extra(
                input=parse_input,
                parser_name=self.parser_name,
                parser_engine=self.parser_engine,
            ),
        )
        data = guard_input_size(read_parse_input_bytes(parse_input))
        if sniff_container(data) in _WORKBOOK_CONTAINERS:
            return ExcelSpreadsheetEngine().parse(parse_input)
        physical_rows = (
            data.count(b"\n")
            + data.count(b"\r")
            - data.count(b"\r\n")
            + int(bool(data) and not data.endswith((b"\n", b"\r")))
        )
        if physical_rows > SPREADSHEET_MAX_ROWS:
            raise ParseError(f"CSV physical row count exceeds parser limit {SPREADSHEET_MAX_ROWS}")
        lines, warnings = self._decode_lines(parse_input, data)
        dialect = _file_dialect(lines, tsv=parse_input_suffix(parse_input) == ".tsv")
        reader = csv.reader(lines, dialect=dialect, strict=True)
        rendered_rows: list[str] = []
        malformed_rows: list[dict[str, object]] = []
        expected_fields: int | None = None
        budget = ParseResourceBudget.for_spreadsheet()
        while True:
            try:
                row = next(reader)
            except StopIteration:
                break
            except csv.Error as exc:
                if "field larger than field limit" in str(exc):
                    raise ParseError(f"Invalid CSV: {exc}") from exc
                warning = f"skipped malformed CSV row at line {reader.line_num}: {exc}"
                self._warn(parse_input, warning)
                warnings.append(warning)
                malformed_rows.append({"line": reader.line_num, "error": str(exc)})
                continue

            budget.consume_row(len(row))
            if not any(cell.strip() for cell in row):
                continue
            if expected_fields is None:
                expected_fields = len(row)
            elif len(row) != expected_fields:
                warning = (
                    f"skipped malformed CSV row at line {reader.line_num}: "
                    f"expected {expected_fields} fields, found {len(row)}"
                )
                self._warn(parse_input, warning)
                warnings.append(warning)
                malformed_rows.append(
                    {
                        "line": reader.line_num,
                        "expected_fields": expected_fields,
                        "found_fields": len(row),
                        # Parsed cells, not a re-joined line: joining drops the
                        # quoting a cell containing the delimiter needs.
                        "cells": row,
                    }
                )
                continue
            rendered = "\t".join(single_line_cell(cell.strip()) for cell in row).rstrip()
            budget.consume_output(len(rendered) + 1)
            rendered_rows.append(rendered)

        content = "\n".join(rendered_rows)
        elements = (
            [
                DocumentElement(
                    id="csv:0",
                    type="table",
                    content=content,
                    metadata={"rows": len(rendered_rows)},
                )
            ]
            if content
            else []
        )
        parser_logger.info(
            "Parsed CSV %s rows=%d content_chars=%d elements=%d",
            input_label(parse_input),
            len(rendered_rows),
            len(content),
            len(elements),
            extra=parser_log_extra(
                input=parse_input,
                parser_name=self.parser_name,
                parser_engine=self.parser_engine,
                rows=len(rendered_rows),
                content_chars=len(content),
                elements=len(elements),
            ),
        )
        return ParsedDocument(
            content=content,
            elements=elements,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            metadata=self.metadata_for(
                parse_input,
                rows=len(rendered_rows),
                malformed_rows=malformed_rows or None,
            ),
            warnings=warnings or None,
        )

    def _decode_lines(
        self,
        parse_input: ParseInput,
        data: bytes,
    ) -> tuple[list[str], list[str]]:
        """Decode row by row, so that a damaged row costs only itself.

        A blank line stands in for each dropped row. The reader skips it, and the
        line numbers it reports stay those of the file.
        """

        if isinstance(parse_input.content, str):
            return parse_input.content.splitlines(keepends=True), []
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                return data.decode("utf-16").splitlines(keepends=True), []
            except UnicodeDecodeError as exc:
                raise ParseError(f"Could not decode UTF-16 CSV input: {exc}") from exc
        lines: list[str] = []
        warnings: list[str] = []
        windows_1252 = _is_windows_1252(data)
        if windows_1252:
            self._warn(parse_input, _WINDOWS_1252_WARNING)
            warnings.append(_WINDOWS_1252_WARNING)
        for line_number, raw_line in enumerate(data.splitlines(keepends=True), start=1):
            encoding = "utf-8-sig" if line_number == 1 else "utf-8"
            try:
                lines.append(raw_line.decode(encoding))
            except UnicodeDecodeError as exc:
                if windows_1252:
                    lines.append(raw_line.decode("cp1252"))
                    continue
                warning = (
                    f"skipped CSV row at line {line_number}: invalid UTF-8 "
                    f"byte at offset {exc.start}"
                )
                self._warn(parse_input, warning)
                warnings.append(warning)
                lines.append("\n")
        if warnings and not any(line.strip() for line in lines):
            # Every physical row failed to decode -- this isn't a few bad rows
            # in an otherwise-good file, it's undecodable input that would
            # otherwise silently surface as an empty document.
            raise TextDecodingError(byte_length=len(data))
        return lines, warnings

    def _warn(self, parse_input: ParseInput, warning: str) -> None:
        parser_logger.warning(
            "%s for %s",
            warning,
            input_label(parse_input),
            extra=parser_log_extra(
                input=parse_input,
                parser_name=self.parser_name,
                parser_engine=self.parser_engine,
            ),
        )


CsvParser = CsvSpreadsheetEngine
