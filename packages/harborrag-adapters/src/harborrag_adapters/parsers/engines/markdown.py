from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.base import HarborParserEngine
from harborrag_adapters.parsers.common.inputs import (
    read_parse_input_bytes,
    read_parse_input_text,
)
from harborrag_adapters.parsers.common.logs import (
    get_parser_logger,
    input_label,
    parser_log_extra,
)
from harborrag_adapters.parsers.common.markdown import (
    MarkdownBlock,
    elements_text,
    markdown_blocks,
)
from harborrag_adapters.parsers.common.validation import guard_input_size
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParsedDocument, ParseInput

parser_logger = get_parser_logger("markdown")


class MarkdownMarkupEngine(HarborParserEngine[ParseInput, ParsedDocument]):
    """Read Markdown files with the shared Markdown step."""

    parser_name: ClassVar[str] = "markdown"
    parser_engine: ClassVar[str] = "python/regex"
    parser_version: ClassVar[str | None] = "1.2.0"
    suffixes: ClassVar[frozenset[str]] = frozenset({"md", "markdown", "mdx"})
    content_types: ClassVar[frozenset[str]] = frozenset({"text/markdown", "text/x-markdown"})

    def parse(self, input: ParseInput) -> ParsedDocument:
        """Extract searchable text while keeping headings, lists, tables and code apart."""
        parse_input = self.coerce_input(input)
        guard_input_size(read_parse_input_bytes(parse_input))
        markdown = read_parse_input_text(parse_input)
        source_id = parse_input.filename or "markdown"
        elements = [
            _element(block, f"{source_id}:{index}")
            for index, block in enumerate(markdown_blocks(markdown))
        ]
        content = elements_text(elements)
        parser_logger.info(
            "Parsed Markdown %s content_chars=%d elements=%d",
            input_label(parse_input),
            len(content),
            len(elements),
            extra=parser_log_extra(
                input=parse_input,
                parser_name=self.parser_name,
                parser_engine=self.parser_engine,
                content_chars=len(content),
                elements=len(elements),
            ),
        )
        return ParsedDocument(
            content=content,
            elements=elements,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            metadata=self.metadata_for(parse_input),
            raw={"markdown": markdown},
        )


def _element(block: MarkdownBlock, element_id: str) -> DocumentElement:
    """Turn a block into an element. A table also says which lines of the file it spans."""
    lines = (
        {"start_line": block.first_line, "end_line": block.last_line}
        if block.kind == "table"
        else {}
    )
    return DocumentElement(
        id=element_id,
        type=block.kind,
        content=block.content,
        metadata={**block.metadata, **lines},
    )
