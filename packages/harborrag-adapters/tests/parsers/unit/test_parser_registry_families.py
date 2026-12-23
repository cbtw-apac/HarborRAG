"""The default registry routes every format to its parser family."""

from __future__ import annotations

import pytest

import harborrag_adapters.parsers as parsers
from harborrag_adapters.parsers import HarborParserFactory, ParseRequest

pytestmark = pytest.mark.unit


def test_root_package_exposes_the_stable_family_api() -> None:
    assert {
        "HarborParserFactory",
        "HarborParserRegistry",
        "ParseRequest",
        "ParseResult",
    } <= set(parsers.__all__)


def test_default_registry_resolves_complete_parser_families() -> None:
    registry = HarborParserFactory().create_registry()

    assert registry.resolve("report.pdf", "application/pdf").parser_name == "pdf"
    assert registry.resolve("scan.tiff", None).parser_name == "image"
    assert registry.resolve("financials.xlsx", None).parser_name == "spreadsheet"
    assert registry.resolve("readme.md", "text/markdown").parser_name == "markup"
    assert registry.resolve("payload.json", None).parser_name == "structured"

    with pytest.raises(ValueError, match="Unknown parser family"):
        registry.create("unknown")


@pytest.mark.asyncio
async def test_parse_request_can_select_a_family_explicitly() -> None:
    registry = HarborParserFactory().create_registry()

    result = await registry.parse_request(
        ParseRequest(
            source_uri="memory://readme",
            parser="markup",
            engine="markdown",
            options={"content": "# Explicit family"},
        )
    )

    assert result.parser_name == "markup"
    assert result.engine_name == "markdown"
