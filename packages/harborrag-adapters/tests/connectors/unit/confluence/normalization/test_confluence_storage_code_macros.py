"""Storage-format code blocks, whose text is held in CDATA inside a macro."""

from __future__ import annotations

import pytest
from confluence_fixtures import page_input, walk

from harborrag_adapters.connectors.confluence.normalization import ConfluencePageNormalizer
from harborrag_core.domain import Document, DocumentBlockKind

pytestmark = [pytest.mark.unit, pytest.mark.blackbox]

SHELL_CODE = 'if [[ -f "$a" ]] > out && [ 1 -lt 2 ]; then\n    echo "<b>&amp;</b>"\nfi'


def _code_macro(code: str, *, name: str = "code") -> str:
    return (
        f'<ac:structured-macro ac:name="{name}" ac:schema-version="1" ac:macro-id="code-1">'
        '<ac:parameter ac:name="language">bash</ac:parameter>'
        '<ac:parameter ac:name="breakoutMode">wide</ac:parameter>'
        f"<ac:plain-text-body><![CDATA[{code}]]></ac:plain-text-body>"
        "</ac:structured-macro>"
    )


def _normalize(storage: str) -> Document:
    return ConfluencePageNormalizer().normalize(
        page_input(adf=None, storage=storage, rendered_html=None)
    )


@pytest.mark.parametrize("name", ["code", "noformat", "Code"])
def test_storage_code_macro_becomes_one_code_element_with_its_exact_text(name: str) -> None:
    document = _normalize(f"<p>Before</p>{_code_macro(SHELL_CODE, name=name)}<p>After</p>")

    assert [(element.type, element.content) for element in document.content] == [
        ("paragraph", "Before"),
        ("code", SHELL_CODE),
        ("paragraph", "After"),
    ]
    code = next(
        block for block in walk(document.blocks[0]) if block.kind == DocumentBlockKind.CODE_BLOCK
    )
    assert code.source_block_id == "code-1"
    assert code.children == ()
    assert document.warnings == ()


def test_storage_code_that_contains_a_cdata_end_marker_is_joined_again() -> None:
    document = _normalize(_code_macro("a[b[0]]]]><![CDATA[> 1"))

    assert [(element.type, element.content) for element in document.content] == [
        ("code", "a[b[0]]> 1")
    ]


def test_storage_code_keeps_the_indentation_of_its_first_line() -> None:
    document = _normalize(_code_macro("\n    first()\n    second()\n"))

    assert [element.content for element in document.content] == ["    first()\n    second()"]


@pytest.mark.parametrize("code", ["", "  \n "])
def test_blank_storage_code_macro_adds_no_element(code: str) -> None:
    document = _normalize(f"<p>Before</p>{_code_macro(code)}")

    assert [element.content for element in document.content] == ["Before"]


def test_storage_code_macro_inside_a_panel_stays_a_code_element() -> None:
    document = _normalize(
        '<ac:structured-macro ac:name="info"><ac:rich-text-body>'
        f"<p>Run this</p>{_code_macro('make install')}"
        "</ac:rich-text-body></ac:structured-macro>"
    )

    assert [(element.type, element.content) for element in document.content] == [
        ("paragraph", "Run this"),
        ("code", "make install"),
    ]


def test_storage_code_macro_in_a_table_cell_keeps_its_text() -> None:
    document = _normalize(
        "<table><tbody><tr><th>Step</th><th>Command</th></tr>"
        f"<tr><td>Install</td><td>{_code_macro('make install')}</td></tr></tbody></table>"
    )

    assert [cell.text for cell in document.table_artifacts[0].cells] == [
        "Step",
        "Command",
        "Install",
        "make install",
    ]


def test_code_macro_without_a_plain_text_body_keeps_its_visible_content() -> None:
    document = _normalize(
        '<ac:structured-macro ac:name="code">'
        "<ac:rich-text-body><p>Keep me</p></ac:rich-text-body></ac:structured-macro>"
    )

    assert [(element.type, element.content) for element in document.content] == [
        ("paragraph", "Keep me")
    ]
    assert document.warnings == ("unsupported Confluence macro preserved: code",)


def test_source_text_of_other_macros_is_not_indexed() -> None:
    document = _normalize(
        '<p>Before</p><ac:structured-macro ac:name="html">'
        "<ac:plain-text-body><![CDATA[<style>body{color:red}</style>]]></ac:plain-text-body>"
        "</ac:structured-macro>"
    )

    assert [element.content for element in document.content] == ["Before"]
    assert document.warnings == ("unsupported Confluence macro preserved: html",)


@pytest.mark.parametrize(
    ("target", "page_id"),
    [
        ('<ri:page ri:content-id="99" ri:content-title="Runbook" />', "99"),
        ('<ri:page ri:content-title="Runbook" />', ""),
        ("", ""),
    ],
)
def test_storage_link_adds_its_custom_text_once(target: str, page_id: str) -> None:
    document = _normalize(
        f"<p>See <ac:link>{target}"
        "<ac:plain-text-link-body><![CDATA[the on-call guide]]></ac:plain-text-link-body>"
        "</ac:link></p>"
    )

    assert [(element.type, element.content) for element in document.content] == [
        ("paragraph", "See \nthe on-call guide")
    ]
    reference = next(
        block
        for block in walk(document.blocks[0])
        if block.kind == DocumentBlockKind.LINK_REFERENCE
    )
    assert reference.text == "the on-call guide"
    assert reference.attributes["target_page_id"] == page_id
