from __future__ import annotations

import pytest
from confluence_fixtures import heading, page_input, paragraph, walk

from harborrag_adapters.connectors.confluence.normalization import (
    ConfluencePageNormalizer,
    UnsupportedConfluenceBodyError,
    filter_macro_parameters,
)
from harborrag_core.domain import DocumentBlockKind

pytestmark = [pytest.mark.unit, pytest.mark.blackbox]


def test_body_representation_fallback_is_explicit_and_unparseable_pages_fail():
    fallback = page_input(
        adf="{broken",
        storage=None,
        rendered_html="<h1>Fallback</h1><p>Visible</p>",
    )

    document = ConfluencePageNormalizer().normalize(fallback)

    assert document.body_representation == "rendered_html"
    assert document.warnings[0].startswith("adf parsing failed")
    assert [element.content for element in document.content] == ["Fallback", "Visible"]

    with pytest.raises(UnsupportedConfluenceBodyError, match="no parseable"):
        ConfluencePageNormalizer().normalize(
            page_input(adf="{broken", storage=None, rendered_html=None)
        )


def test_macro_parameter_filter_drops_credentials_and_sanitizes_urls():
    assert filter_macro_parameters(
        {
            "title": "Safe",
            "token": "secret",
            "name": "https://example.test/path?signature=secret",
            "arbitrary": "discarded",
        }
    ) == {
        "title": "Safe",
        "name": "https://example.test/path",
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://user:password@example.test/path", "https://example.test/path"),
        ("https://user:p@ssword@example.test:8443/path", "https://example.test:8443/path"),
        ("https://user@example.test/path?signature=secret", "https://example.test/path"),
        ("//example.test/path?token=secret#part", "//example.test/path"),
        ("//user:password@example.test/path", "//example.test/path"),
        ("https://user:pass,word@example.test/path", "https://example.test/path"),
        ("https://alex@example.com:password@example.test/path", "https://example.test/path"),
        (
            "Runbook #1: https://user:password@example.test/path?token=secret (draft)",
            "Runbook #1: https://example.test/path (draft)",
        ),
        ("See //user:password@example.test/path?token=secret", "See //example.test/path"),
        (
            "See (https://example.test/path?token=secret) today",
            "See (https://example.test/path) today",
        ),
        ("//localhost?token=secret", "//localhost"),
        ("//[::1]#token=secret", "//[::1]"),
        ("//localhost?secret", "//localhost"),
        ("//localhost#secret", "//localhost"),
        ("//[::1]?secret", "//[::1]"),
        ("https://example.test/pa\rth?token=se\rcret", "https://example.test/pa\rth"),
        ("https://user:pass\rword@example.test/path", "https://example.test/path"),
        ("https://example.test/pa\nth?token=se\ncret", "https://example.test/pa\nth"),
        ("https://user:pass\tword@example.test/path", "https://example.test/path"),
        ("//user:pass\nword@example.test/path", "//example.test/path"),
        (
            "https://example.test/path?name=My Big File&signature=secret (draft)",
            "https://example.test/path (draft)",
        ),
        (
            "https://one.example.test/a?x=1,https://user:password@two.example.test/b?y=2 end",
            "https://one.example.test/a,https://two.example.test/b end",
        ),
        (
            "https://example.test/a?next=https://b.example.test/?token=secret",
            "https://example.test/a",
        ),
        ('"//user:password@example.test/path"', '"//example.test/path"'),
        ("url=//user:password@example.test/path", "url=//example.test/path"),
        (
            "https://one.example.test,//user:password@two.example.test/b",
            "https://one.example.test,//two.example.test/b",
        ),
        (
            "https://one.example.test/a,https://user:password@two.example.test/b",
            "https://one.example.test/a,https://two.example.test/b",
        ),
    ],
)
def test_macro_parameter_urls_lose_their_credentials(value: str, expected: str) -> None:
    assert filter_macro_parameters({"title": value}) == {"title": expected}


@pytest.mark.parametrize(
    "value",
    [
        "https://example.test/@alex",
        "https://example.test and mail alex@example.com",
        "https://example.test,alex@example.com",
        "https://example.test:8443/@alex",
        "file:///shared/alex@example.com",
        "TCP // UDP?",
        "//Team #1",
        "//Why? Because",
        "//[Draft] notes",
        "https://[Draft]/notes",
    ],
)
def test_macro_parameters_without_url_credentials_are_kept_as_written(value: str) -> None:
    assert filter_macro_parameters({"title": value}) == {"title": value}


def test_a_native_expand_title_loses_its_url_credentials() -> None:
    title = "What's new? https://user:password@example.test/path?token=secret"
    page = page_input(
        [{"type": "expand", "attrs": {"title": title}, "content": [paragraph("Body")]}]
    )

    blocks = tuple(walk(ConfluencePageNormalizer().normalize(page).blocks[0]))

    expand = next(block for block in blocks if block.kind == DocumentBlockKind.EXPAND)
    assert expand.title == "What's new? https://example.test/path"


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("https://user:password@example.test/path?token=secret", "https://example.test/path"),
        ("//user:password@example.test:8443/path#part", "//example.test:8443/path#part"),
        ("https://example.test/@alex", "https://example.test/@alex"),
        ("/wiki/spaces/ENG/pages/99#part", "/wiki/spaces/ENG/pages/99#part"),
    ],
)
def test_a_link_target_loses_its_credentials(href: str, expected: str) -> None:
    page = page_input([paragraph("Runbook", marks=[{"type": "link", "attrs": {"href": href}}])])

    blocks = tuple(walk(ConfluencePageNormalizer().normalize(page).blocks[0]))

    link = next(block for block in blocks if block.kind == DocumentBlockKind.LINK_REFERENCE)
    assert link.attributes["target_url"] == expected


@pytest.mark.parametrize(
    "href",
    [
        "https:///user:password@example.test/path",
        "https:/user:password@example.test/path",
        "https:\\\\user:password@example.test/path",
        "https://user:pass#word@example.test/path",
        "https://user:pass/word@example.test/path",
        "https://[Draft]/notes",
    ],
)
def test_a_link_to_an_invalid_address_has_no_target(href: str) -> None:
    page = page_input([paragraph("Runbook", marks=[{"type": "link", "attrs": {"href": href}}])])

    blocks = tuple(walk(ConfluencePageNormalizer().normalize(page).blocks[0]))

    link = next(block for block in blocks if block.kind == DocumentBlockKind.LINK_REFERENCE)
    assert link.attributes["target_url"] == ""


def test_equal_heading_paths_in_sibling_tabs_have_independent_section_identities():
    page = page_input(
        [
            {
                "type": "bodiedExtension",
                "attrs": {"extensionKey": "tabs", "parameters": {"title": "Environment"}},
                "content": [
                    {
                        "type": "bodiedExtension",
                        "attrs": {"extensionKey": "tab", "parameters": {"title": tab_title}},
                        "content": [heading(2, "Limits"), paragraph(f"{tab_title} values")],
                    }
                    for tab_title in ("Development", "Production")
                ],
            }
        ]
    )

    blocks = tuple(walk(ConfluencePageNormalizer().normalize(page).blocks[0]))
    sections = [block for block in blocks if block.kind == DocumentBlockKind.SECTION]

    assert [section.section_path for section in sections] == [("Limits",), ("Limits",)]
    assert [section.tab_path for section in sections] == [
        ("Development",),
        ("Production",),
    ]
    assert sections[0].section_id != sections[1].section_id
