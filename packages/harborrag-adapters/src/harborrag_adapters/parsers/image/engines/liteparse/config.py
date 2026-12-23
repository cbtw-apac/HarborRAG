"""LiteParse settings for images."""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_adapters.parsers.common.option_rules import (
    TEXT,
    concealed,
    or_null,
    require_permitted_options,
)

_OPTION_RULES = {
    "ocr_language": or_null(TEXT),
    "ocr_server_url": concealed(or_null(TEXT)),
}


@dataclass(slots=True)
class LiteParseImageConfig:
    """Language and OCR server LiteParse reads images with.

    Attributes:
        ocr_language: OCR language code. None keeps LiteParse's default.
        ocr_server_url: OCR server endpoint. Blank or None OCRs locally.
    """

    ocr_language: str | None = None
    ocr_server_url: str | None = None

    def __post_init__(self) -> None:
        """Count a blank server URL as None and reject values of another type.

        Raises:
            ValueError: An option is neither text nor None.
        """
        if isinstance(self.ocr_server_url, str):
            self.ocr_server_url = self.ocr_server_url.strip() or None
        require_permitted_options(
            "LiteParse",
            {name: getattr(self, name) for name in _OPTION_RULES},
            _OPTION_RULES,
        )
