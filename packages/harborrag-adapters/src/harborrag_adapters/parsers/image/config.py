"""Settings of the image family."""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_adapters.parsers.common.limits import IMAGE_MAX_PIXELS
from harborrag_adapters.parsers.common.option_rules import (
    BOOLEAN,
    integer_from,
    or_null,
    require_permitted_options,
)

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
