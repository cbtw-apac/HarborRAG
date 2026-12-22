"""White-box unit tests for the text/markdown/html/csv/json parsers."""

from __future__ import annotations

import logging

import pytest

from harborrag_adapters.parsers.errors import ParseError, TextDecodingError
from harborrag_adapters.parsers.markup.engines.html.engine import HtmlMarkupEngine
from harborrag_adapters.parsers.markup.engines.markdown.engine import MarkdownMarkupEngine
from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import CsvSpreadsheetEngine
from harborrag_adapters.parsers.structured.engines.json.engine import JsonStructuredEngine
from harborrag_adapters.parsers.text.engines.plain_text.engine import PlainTextEngine
from harborrag_core.domain.parser import ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.whitebox]

# A handful of invalid UTF-8 bytes inside an otherwise-ASCII document. Before
# the encoding-detection fix, `charset_normalizer` would report a "confident"
# single-byte-codepage guess (commonly cp1251/Cyrillic) for this shape of
# input and every engine below would silently ingest the mis-decoded text
# instead of raising.
_CORRUPTED_ASCII_BYTES = (
    b"Hello world, this is a normal ASCII document with one bad byte: \x81 right there."
)


@pytest.mark.parametrize(
    "parser_cls",
    [
        PlainTextEngine,
        MarkdownMarkupEngine,
        HtmlMarkupEngine,
        CsvSpreadsheetEngine,
        JsonStructuredEngine,
    ],
)
def test_parsers_raise_typed_error_on_undecodable_bytes(parser_cls):
    with pytest.raises(TextDecodingError) as excinfo:
        parser_cls().parse(ParseInput(content=_CORRUPTED_ASCII_BYTES, filename="bad"))
    # TextDecodingError is a ParseError, so bulk ingestion callers that only
    # know about the generic quarantine contract still catch it.
    assert isinstance(excinfo.value, ParseError)


def test_text_parser_compacts_and_emits_paragraph(caplog):
    with caplog.at_level(logging.INFO, logger="harborrag.adapters.parsers.text"):
        document = PlainTextEngine().parse(
            ParseInput(content="  hello  \n\n\n  world  \n", filename="a.txt")
        )
    assert document.parser_name == "text"
    assert document.content == "hello\n\nworld"
    assert [element.type for element in document.elements] == ["paragraph"]
    assert document.elements[0].content == "hello\n\nworld"
    assert "Parsed text input=18b7cb099a9e suffix=.txt size=22 content_chars=12" in caplog.text
    assert "a.txt" not in caplog.text


@pytest.mark.parametrize(
    ("filename", "language"),
    [("job.py", "python"), ("app.ts", "typescript"), ("deploy.yaml", "yaml"), ("run.sh", "bash")],
)
def test_text_parser_keeps_source_files_indented_as_code(filename, language):
    source = "\n\nclass A:\n    def f(self):   \n\n\n        return 1\n\n"
    document = PlainTextEngine().parse(ParseInput(content=source, filename=filename))

    (element,) = document.elements
    assert element.type == "code"
    assert element.metadata == {"filename": filename, "code_language": language}
    assert element.content == "class A:\n    def f(self):\n\n\n        return 1"
    assert document.content == element.content


def test_text_parser_empty_input_has_no_elements():
    document = PlainTextEngine().parse(ParseInput(content="   \n\n", filename="a.txt"))
    assert document.content == ""
    assert document.elements == []


def test_markdown_parser_element_types_and_levels():
    markdown = "# Title\n\nBody paragraph\n\n## Sub\n\n```\ncode line\n```\n"
    document = MarkdownMarkupEngine().parse(ParseInput(content=markdown, filename="d.md"))

    types = [element.type for element in document.elements]
    assert types == ["heading", "paragraph", "heading", "code"]

    headings = [e for e in document.elements if e.type == "heading"]
    assert headings[0].content == "Title"
    assert headings[0].metadata["level"] == 1
    assert headings[1].metadata["level"] == 2

    code = next(e for e in document.elements if e.type == "code")
    assert code.content == "code line"
    # Body text is stripped of markdown markup in the flat content.
    assert "Title" in document.content
    assert "Body paragraph" in document.content
    assert document.raw == {"markdown": markdown}
    assert code.metadata == {}


def test_markdown_parser_records_the_fence_language_on_code_elements():
    markdown = (
        "````py title=x.py\nx = 1\n````\n\n"
        "~~~ts\nlet y = 2\n~~~\n\n"
        "```unterminated-go\npackage main\n"
    )
    document = MarkdownMarkupEngine().parse(ParseInput(content=markdown, filename="d.md"))

    languages = [e.metadata.get("code_language") for e in document.elements if e.type == "code"]
    assert languages == ["python", "typescript", "unterminated-go"]


def test_markdown_code_block_closes_only_on_a_matching_fence():
    # CommonMark: a closing fence uses the opener's character, is at least as
    # long, and carries nothing but whitespace after it.
    markdown = (
        "````markdown\n"
        "```python\n"  # inner opener: trailing text, shorter run
        "x = 1\n"
        "```\n"  # shorter than the opener
        "~~~~\n"  # other fence character
        "```` not a close\n"  # trailing text
        "````  \n"
        "after\n"
    )
    document = MarkdownMarkupEngine().parse(ParseInput(content=markdown, filename="d.md"))

    code = [e for e in document.elements if e.type == "code"]
    assert len(code) == 1
    assert code[0].metadata == {"code_language": "markdown"}
    assert code[0].content == "```python\nx = 1\n```\n~~~~\n```` not a close"
    assert [e.content for e in document.elements if e.type == "paragraph"] == ["after"]


def test_markdown_code_block_closes_on_a_longer_fence():
    # CommonMark: a closing run may be longer than the opener.
    markdown = "````py\nx = 1\n`````\nafter\n"
    document = MarkdownMarkupEngine().parse(ParseInput(content=markdown, filename="d.md"))

    code = [e for e in document.elements if e.type == "code"]
    assert [e.content for e in code] == ["x = 1"]
    assert [e.content for e in document.elements if e.type == "paragraph"] == ["after"]


def test_markdown_fence_indented_four_spaces_past_its_opener_does_not_close_it():
    # CommonMark: a closing fence may be indented at most three spaces.
    markdown = "```python\nx = 1\n    ```\ny = 2\n```\nafter\n"
    document = MarkdownMarkupEngine().parse(ParseInput(content=markdown, filename="d.md"))

    code = [e for e in document.elements if e.type == "code"]
    assert [e.content for e in code] == ["x = 1\n    ```\ny = 2"]
    assert code[0].metadata == {"code_language": "python"}
    assert [e.content for e in document.elements if e.type == "paragraph"] == ["after"]


def test_markdown_fence_nested_in_a_list_item_closes_at_its_own_indentation():
    # A fence inside a list item is indented with the item's content, so its
    # closer is measured from the opener, not from the start of the line.
    markdown = "- step\n\n    ```bash\n    make test\n    ```\n\nafter\n"
    document = MarkdownMarkupEngine().parse(ParseInput(content=markdown, filename="d.md"))

    code = [e for e in document.elements if e.type == "code"]
    assert [e.content for e in code] == ["make test"]
    assert code[0].metadata == {"code_language": "bash"}
    assert [e.content for e in document.elements if e.type == "paragraph"][-1] == "after"


def test_markdown_strips_links_and_emphasis_in_content():
    document = MarkdownMarkupEngine().parse(
        ParseInput(content="See [Harbor](https://x) and *bold*", filename="d.md")
    )
    assert "https://x" not in document.content
    assert "Harbor" in document.content
    assert "bold" in document.content
    assert "*" not in document.content


def test_markdown_parser_preserves_gfm_table_as_structured_element():
    markdown = (
        "# Matrix\n\n"
        "| Store | Required observation |\n"
        "| :--- | ---: |\n"
        "| Qdrant | dense \\| sparse |\n"
        "| FalkorDB | endpoints resolve |\n\n"
        "After the table."
    )

    document = MarkdownMarkupEngine().parse(ParseInput(content=markdown, filename="matrix.md"))

    table = next(element for element in document.elements if element.type == "table")
    assert table.content == (
        "Store\tRequired observation\nQdrant\tdense | sparse\nFalkorDB\tendpoints resolve"
    )
    assert table.metadata == {
        "rows": 3,
        "columns": 2,
        "header_rows": 1,
        "table_format": "markdown",
        "start_line": 3,
        "end_line": 6,
    }
    assert document.elements[-1].content == "After the table."


def test_html_parser_extracts_visible_text_and_strips_script_style():
    html = (
        "<html><head><style>.a{color:red}</style>"
        "<script>evil()</script></head>"
        "<body><p>Visible One</p><p>Visible Two</p></body></html>"
    )
    document = HtmlMarkupEngine().parse(ParseInput(content=html, filename="d.html"))

    assert "Visible One" in document.content
    assert "Visible Two" in document.content
    assert "evil" not in document.content
    assert "color:red" not in document.content
    # Provenance of the extraction backend is recorded honestly.
    assert document.metadata["text_engine"] == "beautifulsoup4/html.parser"
    assert [element.type for element in document.elements] == ["paragraph"]
    assert document.raw == {"html": html}


_LINK_HTML = (
    "<p>Visit "
    '<a href="https://example.com/pricing" title="View pricing">our pricing page</a>'
    " for details.</p>"
)


def test_html_parser_preserves_anchor_href_and_title_as_link_metadata():
    document = HtmlMarkupEngine().parse(ParseInput(content=_LINK_HTML, filename="pricing.html"))

    assert "our pricing page" in document.content
    [paragraph] = document.elements
    assert paragraph.metadata["links"] == [
        {
            "href": "https://example.com/pricing",
            "title": "View pricing",
            "text": "our pricing page",
        }
    ]


def test_html_parser_preserves_anchor_link_metadata_without_beautifulsoup(monkeypatch):
    """The dependency-free stdlib fallback must preserve link metadata too,
    not just the primary BeautifulSoup path."""
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "bs4":
            raise ImportError
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    document = HtmlMarkupEngine().parse(ParseInput(content=_LINK_HTML, filename="pricing.html"))

    assert document.metadata["text_engine"] == "python/html.parser"
    [paragraph] = document.elements
    assert paragraph.metadata["links"] == [
        {
            "href": "https://example.com/pricing",
            "title": "View pricing",
            "text": "our pricing page",
        }
    ]


def test_html_parser_omits_links_key_when_no_anchors_present():
    document = HtmlMarkupEngine().parse(
        ParseInput(content="<p>No links here.</p>", filename="d.html")
    )
    [paragraph] = document.elements
    assert "links" not in paragraph.metadata


def test_csv_parser_renders_tab_separated_and_counts_rows():
    document = CsvSpreadsheetEngine().parse(
        ParseInput(content="name,role\nAda,engineer", filename="t.csv")
    )
    assert document.parser_name == "csv"
    assert document.content == "name\trole\nAda\tengineer"
    assert document.metadata["rows"] == 2
    assert [element.type for element in document.elements] == ["table"]
    assert document.elements[0].metadata["rows"] == 2


def test_csv_parser_sniffs_semicolon_dialect():
    document = CsvSpreadsheetEngine().parse(
        ParseInput(content="a;b;c\n1;2;3\n4;5;6", filename="t.csv")
    )
    # Sniffer detects ';' delimiter and re-emits as tab-separated.
    assert document.content == "a\tb\tc\n1\t2\t3\n4\t5\t6"


def test_csv_parser_handles_tsv_suffix():
    document = CsvSpreadsheetEngine().parse(ParseInput(content="a\tb\n1\t2", filename="t.tsv"))
    assert document.content == "a\tb\n1\t2"


def test_csv_parser_skips_only_row_with_invalid_utf8(caplog):
    """Most bytes beyond ASCII are valid UTF-8 here, so ``\\xff`` is damage."""
    content = b"name,role\nZo\xc3\xab,engineer\n\xffbad,row\nGrace,scientist\n"

    document = CsvSpreadsheetEngine().parse(ParseInput(content=content, filename="t.csv"))

    assert document.content == "name\trole\nZo\u00eb\tengineer\nGrace\tscientist"
    assert document.metadata["rows"] == 3
    assert document.warnings and "invalid UTF-8" in document.warnings[0]
    assert "invalid UTF-8" in caplog.text


def test_csv_parser_skips_a_damaged_row_after_a_utf8_byte_order_mark():
    """The mark declares UTF-8 even when every other row is ASCII."""
    content = b"\xef\xbb\xbfname,role\nAda,engineer\n\xffbad,row\n"

    document = CsvSpreadsheetEngine().parse(ParseInput(content=content, filename="t.csv"))

    assert document.content == "name\trole\nAda\tengineer"
    assert document.warnings and "invalid UTF-8" in document.warnings[0]


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(["id,name", "1,Caf\u00e9", "2,Tea", "3,Milk"], id="one-accent"),
        pytest.param(["id,pr\u00e9nom", "1,Ada", "2,Grace"], id="accented-header"),
        pytest.param(
            ["id,name,city", "1,J\u00e9r\u00f4me,Paris", "2,H\u00e9l\u00e8ne,Lyon", "3,Bob,Nice"],
            id="accents-that-are-also-valid-big5",
        ),
        pytest.param(
            ["id,price,area", "1,\u20ac5 \u2013 \u00a37,20 m\u00b2", "2,\u201c9\u201d,1"],
            id="symbols",
        ),
    ],
)
def test_csv_parser_keeps_every_row_of_a_windows_1252_file(rows, caplog):
    """Excel's plain CSV format writes this code page in the West, not UTF-8."""
    content = "\r\n".join(rows).encode("cp1252")

    document = CsvSpreadsheetEngine().parse(ParseInput(content=content, filename="t.csv"))

    assert document.content.splitlines() == [row.replace(",", "\t") for row in rows]
    assert document.warnings and "not UTF-8" in document.warnings[0]
    assert "not UTF-8" in caplog.text


def test_csv_parser_keeps_a_vertical_tab_inside_a_windows_1252_row():
    """Excel writes a line break inside a cell this way; it does not end the row."""
    content = b"id,note,owner\n1,first\x0bsecond,Ann\n2,plain,Zo\xeb\n"

    document = CsvSpreadsheetEngine().parse(ParseInput(content=content, filename="t.csv"))

    assert document.content == "id\tnote\towner\n1\tfirst second\tAnn\n2\tplain\tZo\u00eb"


@pytest.mark.parametrize(
    "damaged",
    [
        pytest.param("Nguy\u1ec5n V\u0103".encode()[:-1], id="utf8-cut-inside-a-letter"),
        pytest.param(b"Caf\xc3", id="utf8-cut-inside-the-only-accent"),
        pytest.param(b"It\xe2\x80", id="utf8-cut-inside-a-quote"),
        pytest.param("\u0141\u00f3d\u017a".encode("cp1250"), id="polish"),
        pytest.param("\u041c\u043e\u0441\u043a\u0432\u0430".encode("cp1251"), id="cyrillic"),
        pytest.param("\u6771\u4eac".encode("cp932"), id="japanese"),
    ],
)
def test_csv_parser_skips_a_row_it_would_have_to_guess(damaged):
    """Windows-1252 accepts these bytes too, but would store the wrong letters."""
    content = b"id,name\n1,Ada\n2," + damaged + b"\n3,Grace\n"

    document = CsvSpreadsheetEngine().parse(ParseInput(content=content, filename="t.csv"))

    assert document.content == "id\tname\n1\tAda\n3\tGrace"
    assert len(document.warnings) == 1 and "row at line 3" in document.warnings[0]


def test_csv_parser_reads_each_row_of_a_mixed_file_in_its_own_encoding():
    """Exports appended to one file can differ; one UTF-8 row must not cost the others."""
    content = b"id,name\n1,Zo\xc3\xab\n" + b"2,Ren\xe9\n" * 8

    document = CsvSpreadsheetEngine().parse(ParseInput(content=content, filename="t.csv"))

    assert document.content.splitlines()[1:] == ["1\tZo\u00eb"] + ["2\tRen\u00e9"] * 8


def test_csv_parser_reports_file_line_numbers_after_a_skipped_row():
    content = b"name,role\nZo\xc3\xab,engineer\n\xffbad,row\nmalformed\nGrace,scientist\n"

    document = CsvSpreadsheetEngine().parse(ParseInput(content=content, filename="t.csv"))

    assert document.content == "name\trole\nZo\u00eb\tengineer\nGrace\tscientist"
    assert "row at line 3" in document.warnings[0]
    assert "row at line 4" in document.warnings[1]


def test_csv_parser_skips_and_warns_on_field_count_mismatch(caplog):
    document = CsvSpreadsheetEngine().parse(
        ParseInput(content="name,role\nAda,engineer\nmalformed\nGrace,scientist", filename="t.csv")
    )

    assert document.content == "name\trole\nAda\tengineer\nGrace\tscientist"
    assert document.warnings and "expected 2 fields, found 1" in document.warnings[0]
    assert "expected 2 fields, found 1" in caplog.text


_ORDERS_WITH_SHORT_ROW = [
    ["OrderID", "CustomerName", "OrderDate", "Amount"],
    ["8001", "Nguyen Van A", "2026-06-01", "129.50"],
    ["8002", "Tran Thi B", "2026-06-02", "89.00"],
    ["8003", "Le Van C"],
    ["8004", "Pham Thi D", "2026-06-04", "15.20"],
    ["8005", "Hoang Van E", "2026-06-05", "310.00"],
]


@pytest.mark.parametrize("delimiter", [",", ";", "|", "\t"])
def test_csv_parser_reports_short_row_whatever_the_delimiter(delimiter, caplog):
    # One short row is enough to make delimiter sniffing fail. Falling back to
    # a comma then read a ";" or "|" file as one column, so every row had the
    # same width and the short row passed through with no warning at all.
    content = "\n".join(delimiter.join(row) for row in _ORDERS_WITH_SHORT_ROW) + "\n"

    document = CsvSpreadsheetEngine().parse(
        ParseInput(content=content, filename="csv_malformed_row.csv")
    )

    assert "Le Van C" not in document.content
    assert document.content.splitlines() == [
        "\t".join(row) for row in _ORDERS_WITH_SHORT_ROW if row[0] != "8003"
    ]
    assert document.warnings == ["skipped malformed CSV row at line 4: expected 4 fields, found 2"]
    assert "expected 4 fields, found 2" in caplog.text


def test_csv_parser_records_malformed_rows_for_quarantine():
    content = "\n".join(",".join(row) for row in _ORDERS_WITH_SHORT_ROW) + "\n"

    document = CsvSpreadsheetEngine().parse(
        ParseInput(content=content.encode(), filename="orders.csv")
    )

    assert document.metadata["malformed_rows"] == [
        {"line": 4, "expected_fields": 4, "found_fields": 2, "cells": ["8003", "Le Van C"]}
    ]
    assert document.metadata["rows"] == 5


def test_csv_parser_quarantines_parsed_cells_so_quoted_delimiters_survive():
    # Re-joining cells would turn `8003,"Le, Van C"` into three fields.
    content = 'OrderID,Name,Amount\n8001,An,1\n8003,"Le, Van C"\n8004,Binh,4\n'

    document = CsvSpreadsheetEngine().parse(
        ParseInput(content=content.encode(), filename="orders.csv")
    )

    assert document.metadata["malformed_rows"][0]["cells"] == ["8003", "Le, Van C"]


def test_csv_parser_records_rows_rejected_by_the_csv_reader_for_quarantine():
    # An unterminated quote has no field count to report, only the error.
    content = 'OrderID,Name\n8001,An\n8002,"Binh\n'

    document = CsvSpreadsheetEngine().parse(
        ParseInput(content=content.encode(), filename="orders.csv")
    )

    assert document.metadata["malformed_rows"] == [{"line": 3, "error": "unexpected end of data"}]
    assert "8001\tAn" in document.content


def test_csv_header_fallback_ignores_delimiters_inside_quoted_fields():
    from harborrag_adapters.parsers.spreadsheet.engines.csv.engine import _header_dialect

    dialect = _header_dialect(['"First, Name";Amount\n', "An;1\n"], tsv=False)

    assert dialect.delimiter == ";"


def test_csv_parser_reads_escaped_quotes_that_the_sniffed_sample_lacks():
    """The sniffer turns quote escaping off when its sample holds no escaped quote."""
    plain_rows = "".join(f"{index},item,plain\n" for index in range(400))
    content = f'id,name,note\n{plain_rows}400,a,"say ""x, y"" now"\n'

    document = CsvSpreadsheetEngine().parse(
        ParseInput(content=content.encode(), filename="notes.csv")
    )

    assert document.content.splitlines()[-1] == '400\ta\tsay "x, y" now'
    assert document.warnings is None


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\t", "\u2028"])
def test_csv_parser_keeps_a_cell_with_separators_in_one_cell(separator):
    """Tabs and line breaks delimit the rendered table, so a cell cannot hold them."""
    content = f'id,name,note\n1,a,"first{separator}second"\n'

    document = CsvSpreadsheetEngine().parse(
        ParseInput(content=content.encode(), filename="notes.csv")
    )

    assert document.content.splitlines() == ["id\tname\tnote", "1\ta\tfirst second"]


def test_csv_parser_omits_malformed_rows_when_every_row_is_well_formed():
    document = CsvSpreadsheetEngine().parse(ParseInput(content="a,b\n1,2\n", filename="ok.csv"))
    assert "malformed_rows" not in document.metadata


def test_csv_parser_keeps_a_single_legacy_encoded_row_in_real_world_fixture():
    """Only row 9003 goes beyond ASCII, and it is Windows-1252 rather than UTF-8."""
    content = (
        b"OrderID,CustomerName,OrderDate,Amount\n"
        b"9001,Nguyen Van A,2026-06-01,129.50\n"
        b"9002,Tran Thi B,2026-06-02,89.00\n"
        b"9003,Tr\xe1n Th\xe1 C,2026-06-03,245.75\n"
        b"9004,Pham Thi D,2026-06-04,15.20\n"
        b"9005,Hoang Van E,2026-06-05,310.00\n"
    )
    document = CsvSpreadsheetEngine().parse(
        ParseInput(content=content, filename="csv_bad_encoding_row.csv")
    )

    assert document.content == (
        "OrderID\tCustomerName\tOrderDate\tAmount\n"
        "9001\tNguyen Van A\t2026-06-01\t129.50\n"
        "9002\tTran Thi B\t2026-06-02\t89.00\n"
        "9003\tTr\u00e1n Th\u00e1 C\t2026-06-03\t245.75\n"
        "9004\tPham Thi D\t2026-06-04\t15.20\n"
        "9005\tHoang Van E\t2026-06-05\t310.00"
    )
    assert document.metadata["rows"] == 6
    assert document.warnings and "not UTF-8" in document.warnings[0]


def test_json_parser_flattens_jsonpath_lines_and_keeps_raw_json_only():
    document = JsonStructuredEngine().parse(
        ParseInput(content='{"name": "Ada", "nested": {"k": 1}}', filename="d.json")
    )
    assert "$.name: Ada" in document.content
    assert "$.nested.k: 1" in document.content
    assert document.metadata["root_type"] == "dict"
    # raw exposes the decoded json but NOT a pretty-printed duplicate.
    assert set(document.raw) == {"json"}
    assert "pretty_json" not in document.raw
    assert document.raw["json"] == {"name": "Ada", "nested": {"k": 1}}


def test_json_parser_handles_ndjson():
    document = JsonStructuredEngine().parse(
        ParseInput(content='{"a": 1}\n\n{"b": 2}\n', filename="d.ndjson")
    )
    assert document.metadata["root_type"] == "list"
    assert "$[0].a: 1" in document.content
    assert "$[1].b: 2" in document.content


def test_json_flatten_caps_at_max_depth():
    nested: dict = {}
    cursor = nested
    for _ in range(JsonStructuredEngine.MAX_FLATTEN_DEPTH + 50):
        cursor["a"] = {}
        cursor = cursor["a"]

    lines = JsonStructuredEngine._flatten(nested)
    assert any(
        f"<max-depth {JsonStructuredEngine.MAX_FLATTEN_DEPTH} reached>" in line for line in lines
    )


def test_json_flatten_renders_empty_containers():
    assert JsonStructuredEngine._flatten({}) == ["$: {}"]
    assert JsonStructuredEngine._flatten([]) == ["$: []"]
