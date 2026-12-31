"""Request, result and element models shared by every parser family."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.parser import ParsedDocument


@dataclass(slots=True)
class ParsedElement:
    """One normalized content element independent of a provider schema."""

    element_type: str
    content: str
    page_number: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParseRequest:
    """Source identity, routing hints, and caller-selected parser policy."""

    source_uri: str
    filename: str | None = None
    mime_type: str | None = None
    parser: str | None = None
    engine: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParseResult:
    """Normalized output consumed by ingestion regardless of provider."""

    elements: list[ParsedElement]
    text: str
    metadata: dict[str, Any]
    parser_name: str
    engine_name: str
    warnings: list[str] = field(default_factory=list)

    @classmethod
    def from_parsed_document(
        cls,
        document: ParsedDocument,
        *,
        engine_name: str,
    ) -> ParseResult:
        metadata = dict(document.metadata or {})
        return cls(
            elements=[
                ParsedElement(
                    element_type=element.type,
                    content=element.content or "",
                    page_number=_page_number(element),
                    metadata=dict(element.metadata),
                )
                for element in document.elements or ()
            ],
            text=document.content,
            metadata=metadata,
            parser_name=document.parser_name,
            engine_name=engine_name,
            warnings=list(document.warnings or ()),
        )


def _page_number(element: DocumentElement) -> int | None:
    value = element.metadata.get("page_number", element.metadata.get("page"))
    return value if isinstance(value, int) else None
