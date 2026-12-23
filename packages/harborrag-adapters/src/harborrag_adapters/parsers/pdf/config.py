"""Settings of the PDF family."""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_adapters.parsers.common.limits import PDF_MAX_PAGES
from harborrag_adapters.parsers.common.option_rules import (
    integer_from,
    or_null,
    require_permitted_options,
)

MIN_MAX_PAGES = 1
_PARSER_OPTION_RULES = {
    "min_content_chars": integer_from(0),
    "max_pages": or_null(integer_from(MIN_MAX_PAGES)),
}


@dataclass(frozen=True, slots=True)
class PDFParserConfig:
    """Text threshold and page limit of the PDF parser.

    Attributes:
        min_content_chars: Fewest characters an engine must read, 0 or more.
        max_pages: Most pages a PDF may have, at least ``MIN_MAX_PAGES``. None
            turns the check off.
    """

    min_content_chars: int = 20
    max_pages: int | None = PDF_MAX_PAGES

    def __post_init__(self) -> None:
        """Reject an option value outside its permitted type or range.

        Raises:
            ValueError: ``min_content_chars`` is not a non-negative integer, or
                ``max_pages`` is neither None nor an integer of at least
                ``MIN_MAX_PAGES``.
        """
        require_permitted_options(
            "PDF",
            {name: getattr(self, name) for name in _PARSER_OPTION_RULES},
            _PARSER_OPTION_RULES,
        )
