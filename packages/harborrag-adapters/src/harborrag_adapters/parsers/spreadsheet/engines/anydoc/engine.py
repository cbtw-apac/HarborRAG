from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.anydoc import AnyDocEngine
from harborrag_adapters.parsers.common.validation import ParseResourceBudget
from harborrag_adapters.parsers.spreadsheet.base import HarborSpreadsheetEngine


class AnyDocSpreadsheetEngine(AnyDocEngine, HarborSpreadsheetEngine):
    """Read Excel and OpenDocument workbooks, one table per sheet.

    A workbook with several sheets names each one in a heading above its table.
    A formula cell holds the result the workbook was saved with.

    Attributes:
        parser_name: Name of this engine in the parser catalog.
        formats: AnyDoc's names of the formats this engine takes. It calls every
            Excel format ``xlsx``, the binary ones included.
        suffixes: File suffixes this engine accepts.
        content_types: Media types this engine accepts.
    """

    parser_name: ClassVar[str] = "excel"
    formats: ClassVar[frozenset[str]] = frozenset({"ods", "xlsx"})
    suffixes: ClassVar[frozenset[str]] = frozenset(
        {"ods", "xls", "xlsb", "xlsm", "xlsx", "xltm", "xltx"}
    )
    content_types: ClassVar[frozenset[str]] = frozenset(
        {
            "application/vnd.ms-excel",
            "application/vnd.ms-excel.sheet.binary.macroenabled.12",
            "application/vnd.ms-excel.sheet.macroenabled.12",
            "application/vnd.ms-excel.template.macroenabled.12",
            "application/vnd.oasis.opendocument.spreadsheet",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.template",
        }
    )

    def _budget(self) -> ParseResourceBudget:
        return ParseResourceBudget.for_spreadsheet()
