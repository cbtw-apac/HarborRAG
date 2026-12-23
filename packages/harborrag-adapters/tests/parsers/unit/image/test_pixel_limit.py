"""An unreadable or huge image is refused from its header, before it is decoded."""

from __future__ import annotations

import io
import re
import sys

import pytest
from PIL import Image

from harborrag_adapters.parsers.errors import (
    MaxPixelsExceededError,
    ParseError,
    ParserUnavailableError,
    UnreadableImageError,
)
from harborrag_adapters.parsers.image.config import ImageParserConfig
from harborrag_adapters.parsers.image.pixel_limit import check_image

pytestmark = pytest.mark.unit


def _png(width: int = 10, height: int = 10) -> bytes:
    buffer = io.BytesIO()
    Image.new("L", (width, height), color=128).save(buffer, format="PNG")
    return buffer.getvalue()


def test_an_image_within_the_limit_is_accepted() -> None:
    check_image(_png(), max_pixels=100)
    check_image(_png(), max_pixels=None)


def test_an_image_above_the_limit_names_its_size_and_the_limit() -> None:
    with pytest.raises(
        MaxPixelsExceededError,
        match=r"Image 1000x1001 \(1001000 pixels\) exceeds max_pixels 1000000",
    ):
        check_image(_png(1000, 1001), max_pixels=1_000_000)


def test_unreadable_bytes_are_reported_by_size_only() -> None:
    garbage = b"not an image, just plain bytes"

    with pytest.raises(UnreadableImageError) as raised:
        check_image(garbage, max_pixels=100)

    assert f"({len(garbage)} bytes)" in str(raised.value)
    assert "BytesIO" not in str(raised.value)


def test_past_pillows_ceiling_the_configured_limit_is_named_when_it_is_lower(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pillow refuses an image above twice ``MAX_IMAGE_PIXELS`` before reporting its size."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)

    with pytest.raises(MaxPixelsExceededError, match=r"exceeds max_pixels 15\b") as raised:
        check_image(_png(), max_pixels=15)

    assert (raised.value.max_pixels, raised.value.pixel_count) == (15, None)


@pytest.mark.parametrize("max_pixels", [1_000, None])
def test_past_pillows_ceiling_the_ceiling_is_named_when_it_is_lower(
    monkeypatch: pytest.MonkeyPatch, max_pixels: int | None
) -> None:
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)

    with pytest.raises(ParseError, match=r"decompression-bomb ceiling \(20 pixels\)") as raised:
        check_image(_png(), max_pixels=max_pixels)

    assert not isinstance(raised.value, MaxPixelsExceededError)


def test_a_worker_without_pillow_is_reported_as_not_set_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "PIL", None)

    with pytest.raises(ParserUnavailableError, match=r"harborrag-adapters\[image\]"):
        check_image(b"", max_pixels=None)


@pytest.mark.parametrize(
    ("option", "value"),
    [("max_pixels", 0), ("max_pixels", 2.5), ("max_pixels", True), ("enabled", "yes")],
)
def test_an_image_setting_outside_its_range_is_rejected(option: str, value: object) -> None:
    with pytest.raises(ValueError, match=f"Image {option} must be .*got {re.escape(repr(value))}"):
        ImageParserConfig(**{option: value})
