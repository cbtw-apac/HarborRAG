"""PDFs and images: files that one configured engine reads page by page.

The family checks a file before the engine sees it. An engine only reads, so
every engine is guarded the same way, and nothing takes over when it fails.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

from harborrag_adapters.parsers.common.base import HarborParser
from harborrag_adapters.parsers.common.metadata import parse_metadata
from harborrag_adapters.parsers.common.models import ParseRequest, ParseResult
from harborrag_adapters.parsers.common.resources import (
    read_parse_input_bytes,
    request_to_parse_input,
)
from harborrag_adapters.parsers.common.utils import (
    get_parser_logger,
    input_label,
    parser_log_extra,
)
from harborrag_adapters.parsers.common.validation import guard_input_size, wrap_parse_errors
from harborrag_adapters.parsers.errors import UnsupportedParserEngineError
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParsedDocument, ParseInput

parser_logger = get_parser_logger("pages")


@dataclass(slots=True)
class PageReading:
    """What an engine read from one file.

    Attributes:
        content: All text, in reading order.
        elements: The text split into headings, paragraphs, tables and other elements.
        metadata: Extra facts to store on the parsed document.
    """

    content: str = ""
    elements: list[DocumentElement] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class HarborPageEngine(ABC):
    """Reads the pages of a PDF or an image into text.

    Attributes:
        name: Engine name used in configuration and stored on parsed documents.
    """

    name: ClassVar[str]

    @abstractmethod
    def read(self, data: bytes) -> PageReading:
        """Read one file that passed the family's checks.

        Args:
            data: The file's bytes, never empty.

        Returns:
            The text and elements read. A file without text gives empty content.

        Raises:
            ParseError: The engine rejects the file.
            PageReaderDownError: The service that reads the file does not answer.
            ParserUnavailableError: The engine is not set up on this worker.
        """
        raise NotImplementedError


class HarborPageFamilyParser(HarborParser):
    """Family whose files one engine reads.

    Args:
        engine: Engine that reads every file of the family.

    Attributes:
        parser_version: Version stored on parsed documents.
        engine: Engine that reads every file of the family.
    """

    parser_version: ClassVar[str] = "2.0.0"

    def __init__(self, engine: HarborPageEngine) -> None:
        self.engine = engine

    async def parse(self, request: ParseRequest) -> ParseResult:
        """Read the file a request names.

        Args:
            request: Source of the file. An engine it names must be this family's.

        Returns:
            The text, elements and metadata of the file.

        Raises:
            UnsupportedParserEngineError: The request names another engine.
            ParseError: The file is rejected.
            PageReaderDownError: The service that reads the file does not answer.
            ParserUnavailableError: The parser is not set up on this worker.
        """
        if request.engine and request.engine != self.engine.name:
            raise UnsupportedParserEngineError(family=self.parser_name, engine=request.engine)
        document = self.parse_input(request_to_parse_input(request))
        return ParseResult.from_parsed_document(document, engine_name=self.engine.name)

    def parse_input(self, input: ParseInput) -> ParsedDocument:
        """Read one file. A 0-byte file gives an empty document and never reaches the engine.

        Args:
            input: The file, as bytes or a path.

        Returns:
            The text, elements and metadata of the file.

        Raises:
            ParseError: The file breaks a limit or cannot be read.
            PageReaderDownError: The service that reads the file does not answer.
            ParserUnavailableError: The parser is not set up on this worker.
        """
        with wrap_parse_errors(self.parser_name):
            data = guard_input_size(read_parse_input_bytes(input))
            reading = self._read(data) if data else PageReading()
        parser_logger.info(
            "Parsed %s %s engine=%s content_chars=%d elements=%d",
            self.parser_name,
            input_label(input),
            self.engine.name,
            len(reading.content),
            len(reading.elements),
            extra=parser_log_extra(
                input=input,
                parser_name=self.parser_name,
                parser_engine=self.engine.name,
                content_chars=len(reading.content),
                elements=len(reading.elements),
            ),
        )
        return ParsedDocument(
            content=reading.content,
            elements=reading.elements,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            metadata={
                **parse_metadata(input),
                "page_engine": self.engine.name,
                **reading.metadata,
            },
        )

    @abstractmethod
    def _read(self, data: bytes) -> PageReading:
        """Check ``data`` against the family's limits, then read it with the engine."""
        raise NotImplementedError
