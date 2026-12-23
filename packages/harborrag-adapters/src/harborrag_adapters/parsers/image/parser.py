"""The image family: refuses unreadable or huge images, then reads with its one engine."""

from __future__ import annotations

from typing import ClassVar

from harborrag_adapters.parsers.common.pages import (
    HarborPageEngine,
    HarborPageFamilyParser,
    PageReading,
)
from harborrag_adapters.parsers.image.config import ImageParserConfig
from harborrag_adapters.parsers.image.pixel_limit import check_image


class HarborImageParser(HarborPageFamilyParser):
    """Read text from images with one engine, after checking their size.

    An image without text gives an empty document.

    Args:
        engine: Engine that reads every image.
        config: Pixel limit and on/off switch; the defaults when None.

    Attributes:
        parser_name: Parser family name.
        extensions: File suffixes the family reads.
        mime_types: Media types the family reads.
        config: Pixel limit and on/off switch.
    """

    parser_name: ClassVar[str] = "image"
    extensions: frozenset[str] = frozenset(
        {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
    )
    mime_types: frozenset[str] = frozenset(
        {
            "image/png",
            "image/jpeg",
            "image/jpg",
            "image/tiff",
            "image/bmp",
            "image/gif",
            "image/webp",
        }
    )

    def __init__(self, engine: HarborPageEngine, config: ImageParserConfig | None = None) -> None:
        super().__init__(engine)
        self.config = config or ImageParserConfig()

    def _read(self, data: bytes) -> PageReading:
        """Read an image within the pixel limit, or nothing when images are switched off."""
        if not self.config.enabled:
            return PageReading()
        check_image(data, max_pixels=self.config.max_pixels)
        return self.engine.read(data)
