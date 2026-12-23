"""Spreadsheet engine contract."""

from __future__ import annotations

from abc import ABC

from harborrag_adapters.parsers.common.base import HarborParserEngine
from harborrag_core.domain.parser import ParsedDocument, ParseInput


def single_line_cell(text: str) -> str:
    """Return a cell on one line, since tabs and line breaks delimit the table."""

    return " ".join(text.splitlines()).replace("\t", " ")


class HarborSpreadsheetEngine(
    HarborParserEngine[ParseInput, ParsedDocument],
    ABC,
):
    """Provider contract for workbooks and tabular text."""
