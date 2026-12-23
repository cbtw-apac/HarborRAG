"""The image family: refuses unreadable or huge images, then reads with its one engine."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import ClassVar

from harborrag_adapters.parsers.common.option_rules import (
    BOOLEAN,
    integer_from,
    or_null,
    require_permitted_options,
)
from harborrag_adapters.parsers.common.pages import (
    HarborPageEngine,
    HarborPageFamilyParser,
    PageReading,
)
from harborrag_adapters.parsers.errors import (
    MaxPixelsExceededError,
    ParseError,
    ParserUnavailableError,
    UnreadableImageError,
)

IMAGE_MAX_PIXELS = 25_000_000
_PARSER_OPTION_RULES = {
    "enabled": BOOLEAN,
    "max_pixels": or_null(integer_from(1)),
}


@dataclass(frozen=True, slots=True)
class ImageParserConfig:
    """Pixel limit and on/off switch of the image parser.

    Attributes:
        enabled: Read images. False gives every image an empty document.
        max_pixels: Most pixels an image may have, at least 1. None turns the
            check off.
    """

    enabled: bool = True
    max_pixels: int | None = IMAGE_MAX_PIXELS

    def __post_init__(self) -> None:
        """Reject an option value outside its permitted type or range.

        Raises:
            ValueError: ``enabled`` is not a boolean, or ``max_pixels`` is
                neither None nor an integer of at least 1.
        """
        require_permitted_options(
            "Image",
            {name: getattr(self, name) for name in _PARSER_OPTION_RULES},
            _PARSER_OPTION_RULES,
        )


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


def check_image(data: bytes, *, max_pixels: int | None) -> None:
    """Refuse an image Pillow cannot identify or whose bitmap is too large.

    Args:
        data: The image file.
        max_pixels: Most pixels allowed. None leaves only Pillow's own ceiling.

    Raises:
        MaxPixelsExceededError: The image has more than ``max_pixels`` pixels.
        UnreadableImageError: The file is not an image Pillow knows.
        ParseError: Pillow's own pixel ceiling refused the image.
        ParserUnavailableError: Pillow is not installed.
    """
    try:
        from PIL import Image
    except ImportError as error:
        raise ParserUnavailableError(
            "Checking images requires `Pillow`; install `harborrag-adapters[image]`."
        ) from error
    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
    except Image.UnidentifiedImageError as error:
        raise UnreadableImageError(size_bytes=len(data)) from error
    except Image.DecompressionBombError as error:
        ceiling = 2 * (Image.MAX_IMAGE_PIXELS or 0)
        if max_pixels is not None and max_pixels <= ceiling:
            raise MaxPixelsExceededError(more_than=ceiling, max_pixels=max_pixels) from error
        raise ParseError(
            f"Image refused: Pillow's decompression-bomb ceiling ({ceiling} pixels) is below "
            f"the configured max_pixels {max_pixels}."
        ) from error
    if max_pixels is not None and width * height > max_pixels:
        raise MaxPixelsExceededError(width=width, height=height, max_pixels=max_pixels)
