"""Families that share their formats out among engines, one engine per format."""

from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.base import HarborParser, HarborParserEngine
from harborrag_adapters.parsers.common.inputs import (
    input_content_type,
    parse_input_suffix,
    request_to_parse_input,
)
from harborrag_adapters.parsers.common.models import ParseRequest, ParseResult
from harborrag_adapters.parsers.errors import UnsupportedParserEngineError
from harborrag_core.domain.parser import ParsedDocument, ParseInput

type FamilyEngine = HarborParserEngine[ParseInput, ParsedDocument]


class HarborSingleEngineFamilyParser(HarborParser):
    """Family that picks an engine by a file's suffix, then by its media type.

    Args:
        engines: Engines of the family, at least one. No two may share a name, a
            suffix or a media type.

    Attributes:
        parser_name: Parser family name.
        engines: Engines of the family.
        extensions: File suffixes the engines read.
        mime_types: Media types the engines read.
    """

    parser_name: ClassVar[str]

    def __init__(self, engines: tuple[FamilyEngine, ...]) -> None:
        if not engines:
            raise ValueError(f"{self.parser_name} parser requires at least one engine")
        self.engines = engines
        self._by_name: dict[str, FamilyEngine] = {}
        self._by_extension: dict[str, FamilyEngine] = {}
        self._by_mime_type: dict[str, FamilyEngine] = {}
        for engine in engines:
            self._register(engine)
        self.extensions = frozenset(self._by_extension)
        self.mime_types = frozenset(self._by_mime_type)

    async def parse(self, request: ParseRequest) -> ParseResult:
        """Read the file a request names, with the engine it names or the format's own.

        Args:
            request: Source of the file.

        Returns:
            The text, elements and metadata of the file.

        Raises:
            UnsupportedParserEngineError: No engine has that name or reads that format.
            ParseError: The file is rejected.
        """
        parse_input = request_to_parse_input(request)
        engine = self.engine(request.engine) if request.engine else self._engine_for(parse_input)
        result = ParseResult.from_parsed_document(
            engine.parse(parse_input), engine_name=engine.name
        )
        result.parser_name = self.parser_name
        return result

    def parse_input(self, input: ParseInput) -> ParsedDocument:
        """Read one file with the engine of its format.

        Args:
            input: The file, as bytes, text or a path.

        Returns:
            The text, elements and metadata of the file.

        Raises:
            UnsupportedParserEngineError: No engine reads that format.
            ParseError: The file is rejected.
        """
        return self._engine_for(input).parse(input)

    def engine(self, name: str) -> FamilyEngine:
        """Return the engine called ``name``.

        Args:
            name: Engine name, such as ``docx``.

        Returns:
            The engine.

        Raises:
            UnsupportedParserEngineError: The family has no such engine.
        """
        try:
            return self._by_name[name]
        except KeyError as error:
            raise UnsupportedParserEngineError(family=self.parser_name, engine=name) from error

    def _engine_for(self, parse_input: ParseInput) -> FamilyEngine:
        """Return the engine that reads the file's suffix, or else its media type."""
        engine = self._by_extension.get(parse_input_suffix(parse_input)) or self._by_mime_type.get(
            input_content_type(parse_input)
        )
        if engine is None:
            raise UnsupportedParserEngineError(family=self.parser_name, engine="<unresolved>")
        return engine

    def _register(self, engine: FamilyEngine) -> None:
        if engine.name in self._by_name:
            raise ValueError(f"Duplicate {self.parser_name} parser engine: {engine.name!r}")
        self._by_name[engine.name] = engine
        for routes, values in (
            (self._by_extension, engine.suffixes),
            (self._by_mime_type, engine.content_types),
        ):
            for value in values:
                existing = routes.setdefault(value, engine)
                if existing is not engine:
                    raise ValueError(
                        f"Duplicate {self.parser_name} parser route {value!r}: "
                        f"{existing.name!r} and {engine.name!r}"
                    )
