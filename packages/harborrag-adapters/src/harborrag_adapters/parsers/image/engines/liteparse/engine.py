"""Reads images with LiteParse, on its OCR server when one is configured."""

from __future__ import annotations

from typing import Any, ClassVar

from harborrag_adapters._shared.text.normalization import strip_code_fences
from harborrag_adapters.parsers.common.pages import HarborPageEngine, PageReading
from harborrag_adapters.parsers.errors import ParseError, ParserUnavailableError
from harborrag_adapters.parsers.image.engines.liteparse.config import LiteParseImageConfig
from harborrag_core.domain.element import DocumentElement


class LiteParseImageEngine(HarborPageEngine):
    """Read an image as one block of text.

    Args:
        options: Language and OCR server; LiteParse's defaults when None.

    Attributes:
        name: Engine name.
        options: Language and OCR server.
    """

    name: ClassVar[str] = "liteparse"

    def __init__(self, options: LiteParseImageConfig | None = None) -> None:
        self.options = options or LiteParseImageConfig()
        self._cached_parser: Any = None

    def read(self, data: bytes) -> PageReading:
        """Run LiteParse on one image and drop the fences it puts around plain text.

        Args:
            data: The image file.

        Returns:
            The text as one element, or an empty reading.

        Raises:
            ParseError: LiteParse cannot read the image.
            ParserUnavailableError: LiteParse is not installed.
        """
        parser = self._parser()
        try:
            result = parser.parse(data)
        except Exception as error:  # noqa: BLE001 - external parser boundary
            raise ParseError(f"LiteParse could not read image: {type(error).__name__}") from error
        content = strip_code_fences(str(getattr(result, "text", "") or "")).strip()
        if not content:
            return PageReading()
        return PageReading(
            content=content,
            elements=[DocumentElement(id="image:ocr:0", type="image", content=content)],
        )

    def _parser(self) -> Any:
        """Return the LiteParse instance, built once because building it is slow."""
        if self._cached_parser is None:
            try:
                from liteparse import LiteParse
            except ImportError as error:
                raise ParserUnavailableError(
                    "Reading images with LiteParse requires the `liteparse` package; "
                    "install `harborrag-adapters[image]`."
                ) from error
            options: dict[str, Any] = {"ocr_enabled": True, "quiet": True}
            if self.options.ocr_language:
                options["ocr_language"] = self.options.ocr_language
            if self.options.ocr_server_url:
                options["ocr_server_url"] = self.options.ocr_server_url
            self._cached_parser = LiteParse(**options)
        return self._cached_parser
