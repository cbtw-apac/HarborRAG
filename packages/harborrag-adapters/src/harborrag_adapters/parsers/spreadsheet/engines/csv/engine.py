from __future__ import annotations

import csv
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
from harborrag_adapters.parsers.spreadsheet.base import HarborSpreadsheetEngine
from harborrag_adapters.parsers.spreadsheet.engines.openpyxl.engine import (
    ExcelSpreadsheetEngine,
)
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParsedDocument, ParseInput

parser_logger = get_parser_logger("csv")

_DELIMITERS = ",;\t|"
_WORKBOOK_CONTAINERS = frozenset({ContainerKind.ZIP, ContainerKind.OLE})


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


def _cell_text(cell: str) -> str:
    """Return a cell on one line, since tabs and line breaks delimit the table."""

    return " ".join(cell.strip().splitlines()).replace("\t", " ")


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
            rendered = "\t".join(_cell_text(cell) for cell in row).rstrip()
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
        """Decode independent physical rows so one bad row remains recoverable."""

        if isinstance(parse_input.content, str):
            return parse_input.content.splitlines(keepends=True), []
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                return data.decode("utf-16").splitlines(keepends=True), []
            except UnicodeDecodeError as exc:
                raise ParseError(f"Could not decode UTF-16 CSV input: {exc}") from exc

        lines: list[str] = []
        warnings: list[str] = []
        for line_number, raw_line in enumerate(data.splitlines(keepends=True), start=1):
            encoding = "utf-8-sig" if line_number == 1 else "utf-8"
            try:
                lines.append(raw_line.decode(encoding))
            except UnicodeDecodeError as exc:
                warning = (
                    f"skipped CSV row at line {line_number}: invalid UTF-8 "
                    f"byte at offset {exc.start}"
                )
                self._warn(parse_input, warning)
                warnings.append(warning)
        if not lines and warnings:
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
