"""Reads Office files with AnyDoc, a local library that answers in Markdown.

The document, spreadsheet and presentation families each have an engine here that
only names its formats. A file's content decides how it is read, not its name, so a
Word 97 file called ``.docx`` is still read. Nothing leaves this machine.

AnyDoc itself runs in ``anydoc_child.py``, a process with limits on memory and
time, so a crafted file stops that process and not the worker.

Typical usage example:

    engine = AnyDocDocumentEngine()
    document = engine.parse(ParseInput(content=docx_bytes, filename="report.docx"))
"""

from __future__ import annotations

import signal
import subprocess
import sys
import zipfile
from collections.abc import Iterable
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from typing import ClassVar

from harborrag_adapters.parsers.common.base import HarborParserEngine
from harborrag_adapters.parsers.common.inputs import read_parse_input_bytes
from harborrag_adapters.parsers.common.logs import (
    get_parser_logger,
    input_label,
    parser_log_extra,
)
from harborrag_adapters.parsers.common.markdown import elements_text, markdown_elements
from harborrag_adapters.parsers.common.validation import (
    ParseResourceBudget,
    guard_input_size,
    is_ole_file,
    open_guarded_zip,
    raise_if_password_protected_document,
    wrap_parse_errors,
)
from harborrag_adapters.parsers.errors import (
    ParseError,
    ParserUnavailableError,
    PasswordProtectedError,
    UnsupportedFormatError,
)
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParsedDocument, ParseInput

parser_logger = get_parser_logger("anydoc")

_CHILD = Path(__file__).with_name("anydoc_child.py")
_MEMORY_BYTES = 2 * 1024**3
_TIMEOUT_SECONDS = 120
"""Far above what a real file needs: 200,000 cells take under two seconds and 0.5 GB."""


class AnyDocEngine(HarborParserEngine[ParseInput, ParsedDocument]):
    """Convert one Office file to Markdown and split that into elements.

    Attributes:
        parser_engine: Engine name recorded in parse metadata and errors.
        parser_version: Version recorded with each parse result.
        formats: AnyDoc's names of the formats this engine takes.
    """

    parser_engine: ClassVar[str] = "anydoc"
    parser_version: ClassVar[str | None] = "2.0.0"
    formats: ClassVar[frozenset[str]]

    def parse(self, input: ParseInput) -> ParsedDocument:
        """Read the headings, text, lists and tables of one file.

        Args:
            input: The file's bytes or path.

        Returns:
            Its elements in reading order, or an empty result for an empty file.

        Raises:
            ParseError: The file is damaged, encrypted, too large, or not in a
                format this engine takes.
            ParserUnavailableError: ``firecrawl-anydoc`` is not installed.
        """
        parse_input = self.coerce_input(input)
        data = guard_input_size(read_parse_input_bytes(parse_input))
        if not data:
            return self.empty_result(parse_input)
        with wrap_parse_errors(self.parser_engine):
            _guard_container(data)
        budget = self._budget()
        markdown = self._markdown(data, max_characters=budget.max_output_characters)
        elements = markdown_elements(markdown, source_id=self.parser_name)
        _consume_tables(budget, elements)
        parser_logger.info(
            "Parsed Office file %s elements=%d",
            input_label(parse_input),
            len(elements),
            extra=parser_log_extra(
                input=parse_input,
                parser_name=self.parser_name,
                parser_engine=self.parser_engine,
                input_bytes=len(data),
                elements=len(elements),
            ),
        )
        return ParsedDocument(
            content=elements_text(elements),
            elements=elements,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            metadata=self.metadata_for(parse_input),
        )

    def _budget(self) -> ParseResourceBudget:
        """Return the limits on the text and tables of one file."""
        return ParseResourceBudget()

    def _markdown(self, data: bytes, *, max_characters: int) -> str:
        """Convert the file in a child process and turn its answer into text or an error."""
        if find_spec("anydoc") is None:
            raise ParserUnavailableError(
                "Reading Office files requires `firecrawl-anydoc`; "
                "install `harborrag-adapters[parsers]`."
            )
        outcome, text = _run_child(data, self.formats, max_characters)
        match outcome:
            case "converted":
                return text
            case "encrypted":
                raise PasswordProtectedError("The file is password-protected")
            case "unsupported":
                raise UnsupportedFormatError(
                    f"The file is {text or 'damaged or of an unknown format'}, "
                    f"not one of {', '.join(sorted(self.formats))}"
                )
            case "too long":
                raise ParseError(f"Parser output exceeds character limit {max_characters}")
        raise ParseError(f"anydoc failed to parse input: {text}")


class AnyDocDocumentEngine(AnyDocEngine):
    """Read Word, OpenDocument text and RTF files.

    Attributes:
        parser_name: Name of this engine in the parser catalog.
        formats: AnyDoc's names of the formats this engine takes.
        suffixes: File suffixes this engine accepts.
        content_types: Media types this engine accepts.
    """

    parser_name: ClassVar[str] = "docx"
    formats: ClassVar[frozenset[str]] = frozenset({"doc", "docx", "odt", "rtf"})
    suffixes: ClassVar[frozenset[str]] = frozenset({"doc", "docm", "docx", "odt", "rtf"})
    content_types: ClassVar[frozenset[str]] = frozenset(
        {
            "application/msword",
            "application/rtf",
            "application/vnd.ms-word.document.macroenabled.12",
            "application/vnd.oasis.opendocument.text",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "text/rtf",
        }
    )


class AnyDocSpreadsheetEngine(AnyDocEngine):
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


class AnyDocPresentationEngine(AnyDocEngine):
    """Read PowerPoint and OpenDocument presentations, speaker notes included.

    A slide's title becomes a heading above the slide's text.

    Attributes:
        parser_name: Name of this engine in the parser catalog.
        formats: AnyDoc's names of the formats this engine takes.
        suffixes: File suffixes this engine accepts.
        content_types: Media types this engine accepts.
    """

    parser_name: ClassVar[str] = "pptx"
    formats: ClassVar[frozenset[str]] = frozenset({"odp", "ppt", "pptx"})
    suffixes: ClassVar[frozenset[str]] = frozenset(
        {"odp", "pps", "ppsm", "ppsx", "ppt", "pptm", "pptx"}
    )
    content_types: ClassVar[frozenset[str]] = frozenset(
        {
            "application/vnd.ms-powerpoint",
            "application/vnd.ms-powerpoint.presentation.macroenabled.12",
            "application/vnd.ms-powerpoint.slideshow.macroenabled.12",
            "application/vnd.oasis.opendocument.presentation",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
        }
    )


def _run_child(data: bytes, formats: frozenset[str], max_characters: int) -> tuple[str, str]:
    """Run AnyDoc on the file and return its outcome with the Markdown or the reason."""
    command = [
        sys.executable,
        "-I",
        str(_CHILD),
        str(_MEMORY_BYTES),
        str(max_characters),
        ",".join(formats),
    ]
    try:
        child = subprocess.run(
            command, input=data, capture_output=True, timeout=_TIMEOUT_SECONDS, check=False
        )
    except subprocess.TimeoutExpired:
        return "failed", f"no result after {_TIMEOUT_SECONDS} seconds"
    if child.returncode == -signal.SIGABRT:
        return "failed", f"it needs more than {_MEMORY_BYTES // 1024**3} GB of memory"
    if child.returncode != 0:
        raise RuntimeError(f"The AnyDoc process ended with code {child.returncode}")
    outcome, _, text = child.stdout.decode().partition("\n")
    return outcome, text


def _guard_container(data: bytes) -> None:
    """Refuse an encrypted file, and a ZIP package that unpacks to far more than its size."""
    if is_ole_file(data) or not zipfile.is_zipfile(BytesIO(data)):
        raise_if_password_protected_document(data)
        return
    with open_guarded_zip(data) as archive:
        raise_if_password_protected_document(data, archive=archive)


def _consume_tables(budget: ParseResourceBudget, elements: Iterable[DocumentElement]) -> None:
    """Count the rows and cells of every table against the budget."""
    for element in elements:
        if element.type == "table":
            for row in (element.content or "").splitlines():
                budget.consume_row(row.count("\t") + 1)
