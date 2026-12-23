from __future__ import annotations

from typing import Any, ClassVar

from harborrag_adapters._shared.text.normalization import compact_text, strip_code_fences
from harborrag_adapters.parsers.common.pages import HarborPageEngine, PageReading
from harborrag_adapters.parsers.errors import ParseError, ParserUnavailableError
from harborrag_adapters.parsers.pdf.engines.liteparse.config import (
    LiteParsePDFConfig,
)
from harborrag_adapters.parsers.pdf.normalization import (
    content_element,
    content_from_any,
)
from harborrag_adapters.parsers.pdf.resources import materialized_pdf_path
from harborrag_adapters.parsers.pdf.utils import merge_dataclass_options
from harborrag_core.domain.element import DocumentElement


class LiteParsePDFEngine(HarborPageEngine):
    """Adapter for LlamaIndex LiteParse.

    LiteParse is the local-first document parser from LlamaIndex. Its Python
    package exposes ``from liteparse import LiteParse`` and returns parsed text
    on ``result.text`` with per-page structured layout available on
    ``result.pages``.
    """

    name: ClassVar[str] = "liteparse"

    def __init__(
        self,
        options: LiteParsePDFConfig | None = None,
        **overrides: Any,
    ) -> None:
        """Create a LiteParse backend from options plus keyword overrides."""

        self.options = merge_dataclass_options(
            options,
            LiteParsePDFConfig,
            overrides,
        )
        self._cached_parser: Any = None

    def read(self, data: bytes) -> PageReading:
        """Run LiteParse on one PDF.

        Args:
            data: The PDF file.

        Returns:
            One element per page.

        Raises:
            ParseError: LiteParse cannot read the PDF.
            ParserUnavailableError: LiteParse is not installed.
        """
        parser = self._parser()
        try:
            result = self._parse_with_liteparse(parser, data)
        except Exception as exc:  # noqa: BLE001 - external parser boundary
            raise ParseError(f"LiteParse could not parse PDF: {type(exc).__name__}") from exc

        content = self._content_from_result(result)
        return PageReading(
            content=content,
            elements=self._elements_from_result(result, content),
            metadata={
                "liteparse_output_format": self.options.output_format,
                "liteparse_ocr_enabled": self.options.ocr_enabled,
                "liteparse_target_pages": self.options.target_pages,
                "page_count": self._page_count(result),
            },
        )

    def _parser(self) -> Any:
        """Build or reuse the LiteParse parser instance."""

        if self.options.parser is not None:
            return self.options.parser
        if self._cached_parser is not None:
            return self._cached_parser

        try:
            from liteparse import LiteParse
        except ImportError as exc:
            raise ParserUnavailableError(
                "PDF parsing with LiteParse requires the LlamaIndex `liteparse` "
                "package; install `harborrag-adapters[pdf]` or "
                "`pip install liteparse`."
            ) from exc

        # Reuse across documents: building LiteParse loads models and is too
        # costly to redo per document during bulk ingestion.
        self._cached_parser = LiteParse(**self._constructor_kwargs())
        return self._cached_parser

    def _constructor_kwargs(self) -> dict[str, Any]:
        """Translate backend options into LiteParse constructor keyword arguments."""

        values = {
            "output_format": self.options.output_format,
            "image_mode": self.options.image_mode,
            "extract_links": self.options.extract_links,
            "ocr_enabled": self.options.ocr_enabled,
            "ocr_language": self.options.ocr_language,
            "ocr_server_url": self.options.ocr_server_url,
            "tessdata_path": (
                str(self.options.tessdata_path) if self.options.tessdata_path is not None else None
            ),
            "max_pages": self.options.max_pages,
            "target_pages": self.options.target_pages,
            "dpi": self.options.dpi,
            "preserve_very_small_text": self.options.preserve_very_small_text,
            "quiet": self.options.quiet,
            "num_workers": self.options.num_workers,
        }
        return {
            key: value
            for key, value in {**values, **self.options.extra_options}.items()
            if value is not None
        }

    def _parse_with_liteparse(self, parser: Any, data: bytes) -> Any:
        """Call LiteParse with either a materialized path or raw bytes."""

        parse = getattr(parser, "parse", None)
        if not callable(parse):
            raise ImportError("LiteParse parser does not expose `parse`.")

        input_mode = self.options.input_mode.lower().strip()
        if input_mode == "bytes":
            return parse(data)
        if input_mode != "path":
            raise ValueError("LiteParse input_mode must be `path` or `bytes`.")

        with materialized_pdf_path(data) as path:
            return parse(str(path))

    def _content_from_result(self, result: Any) -> str:
        """Read LiteParse's primary text field with a generic fallback.

        Only falls back to normalizing the whole ``result`` object when the
        ``text`` attribute is missing or ``None``; a present-but-empty string
        is a genuine empty extraction and must not be treated as "missing".
        """

        text = getattr(result, "text", None)
        content = content_from_any(text) if text is not None else content_from_any(result)
        if self.options.strip_code_fences:
            content = strip_code_fences(content)
        return content

    def _elements_from_result(
        self,
        result: Any,
        content: str,
    ) -> list[DocumentElement]:
        """Prefer per-page LiteParse output, falling back to one content element."""

        elements = []
        for page_index, page in enumerate(getattr(result, "pages", []) or [], start=1):
            page_number = self._page_number(page, page_index)
            page_text = self._page_text(page)
            if self.options.strip_code_fences:
                # Per-page text mirrors the document markdown, so it carries
                # the same spurious fences the joined content is cleaned of.
                page_text = strip_code_fences(page_text).strip()
            if not page_text:
                continue
            elements.append(
                DocumentElement(
                    id=f"pdf:{self.name}:page:{page_number}",
                    type="paragraph",
                    content=page_text,
                    metadata={"page": page_number, "engine": self.name},
                )
            )
        return elements or content_element(self.name, content)

    @staticmethod
    def _page_count(result: Any) -> int | None:
        """Return page count when LiteParse exposes a pages collection."""

        pages = getattr(result, "pages", None)
        if pages is None:
            return None
        try:
            return len(pages)
        except TypeError:
            return None

    @staticmethod
    def _page_number(page: Any, fallback: int) -> int:
        """Read page numbering from dict or object results."""

        if isinstance(page, dict):
            value = page.get("page_num") or page.get("page_number") or page.get("page")
        else:
            value = (
                getattr(page, "page_num", None)
                or getattr(page, "page_number", None)
                or getattr(page, "page", None)
            )
        if value is None:
            return fallback
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    @staticmethod
    def _page_text(page: Any) -> str:
        """Extract page text from either a direct text field or text items."""

        if isinstance(page, dict):
            text = page.get("text")
            text_items = page.get("text_items") or page.get("textItems") or []
        else:
            text = getattr(page, "text", None)
            text_items = getattr(page, "text_items", None) or []
        if text:
            return compact_text(str(text))

        parts = []
        for item in text_items:
            item_text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
            if item_text:
                parts.append(str(item_text))
        return compact_text("\n".join(parts))
