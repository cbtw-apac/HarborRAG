"""Refuse an image that is unreadable or too large before an engine decodes it.

Pillow reads only the header here, so a small file that expands to a huge
bitmap is refused before any pixel is decoded.
"""

from __future__ import annotations

from io import BytesIO

from harborrag_adapters.parsers.errors import (
    MaxPixelsExceededError,
    ParseError,
    ParserUnavailableError,
    UnreadableImageError,
)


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
