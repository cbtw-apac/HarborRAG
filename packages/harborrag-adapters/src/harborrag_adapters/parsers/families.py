"""The families whose files are read on the worker, one engine per format.

PDFs and images go to a page reader instead; see ``pdf.py`` and ``image.py``.
"""

from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.family import HarborSingleEngineFamilyParser


class HarborDocumentParser(HarborSingleEngineFamilyParser):
    """Word-processing files and e-books."""

    parser_name: ClassVar[str] = "document"


class HarborSpreadsheetParser(HarborSingleEngineFamilyParser):
    """Workbooks and delimited text."""

    parser_name: ClassVar[str] = "spreadsheet"


class HarborPresentationParser(HarborSingleEngineFamilyParser):
    """Slides and their speaker notes."""

    parser_name: ClassVar[str] = "presentation"


class HarborMarkupParser(HarborSingleEngineFamilyParser):
    """HTML pages and Markdown."""

    parser_name: ClassVar[str] = "markup"


class HarborStructuredParser(HarborSingleEngineFamilyParser):
    """JSON and JSON Lines records."""

    parser_name: ClassVar[str] = "structured"


class HarborTextParser(HarborSingleEngineFamilyParser):
    """Plain text, logs, configuration and source code."""

    parser_name: ClassVar[str] = "text"
