from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.anydoc import AnyDocEngine
from harborrag_adapters.parsers.presentation.base import HarborPresentationEngine


class AnyDocPresentationEngine(AnyDocEngine, HarborPresentationEngine):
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
