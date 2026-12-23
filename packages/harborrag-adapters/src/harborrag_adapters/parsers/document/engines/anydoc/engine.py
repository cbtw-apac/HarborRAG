from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.anydoc import AnyDocEngine
from harborrag_adapters.parsers.document.base import HarborDocumentEngine


class AnyDocDocumentEngine(AnyDocEngine, HarborDocumentEngine):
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
