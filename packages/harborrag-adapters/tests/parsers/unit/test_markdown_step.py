"""The Markdown step every reader's output goes through."""

from __future__ import annotations

import time

import pytest

from harborrag_adapters.parsers.common.markdown import (
    elements_text,
    markdown_blocks,
    markdown_elements,
    plain_text,
)

pytestmark = pytest.mark.unit


def _kinds(markdown: str) -> list[tuple[str, str]]:
    return [(block.kind, block.content) for block in markdown_blocks(markdown)]


def test_blocks_keep_their_kind_and_order() -> None:
    markdown = (
        "# Setup\n\nInstall the *worker*\nand start it.\n\n- first\n- second\n\n"
        "```bash\nmake run\n```\n\n[^1]: Needs **root**.\n\n---\n\n> A quoted note\n"
    )

    assert _kinds(markdown) == [
        ("heading", "Setup"),
        ("paragraph", "Install the worker\nand start it."),
        ("list", "- first\n- second"),
        ("code", "make run"),
        ("footnote", "[1] Needs root."),
        ("paragraph", "A quoted note"),
    ]


def test_headings_carry_their_level() -> None:
    blocks = list(markdown_blocks("# One\n### Three ###\n####### seven hashes"))

    assert [(block.kind, block.content, block.metadata) for block in blocks] == [
        ("heading", "One", {"level": 1}),
        ("heading", "Three", {"level": 3}),
        ("paragraph", "####### seven hashes", {}),
    ]


def test_a_nested_list_stays_one_list_when_blank_lines_separate_its_items() -> None:
    markdown = "1. Drain\n\n   - stop workers\n\n   - wait\n\n2. Deploy\n\nAfterwards, check."

    assert _kinds(markdown) == [
        ("list", "1. Drain\n   - stop workers\n   - wait\n2. Deploy"),
        ("paragraph", "Afterwards, check."),
    ]


def test_a_year_that_starts_a_line_does_not_split_its_paragraph() -> None:
    assert _kinds("The first release came in\n2019. It had no scheduler.") == [
        ("paragraph", "The first release came in\n2019. It had no scheduler.")
    ]


@pytest.mark.parametrize(
    ("markdown", "content", "header_rows"),
    [
        pytest.param("| a | b |\n|---|---|\n| 1 | 2 |", "a\tb\n1\t2", 1, id="header"),
        pytest.param("|  |  |\n|---|---|\n| 1 | 2 |", "1\t2", 0, id="empty-header"),
        pytest.param(
            "| a | b |\n|---|---|\n| 1 |\n| 1 | 2 | 3 |", "a\tb\t\n1\t\t\n1\t2\t3", 1, id="uneven"
        ),
        pytest.param("| a |\n|---|\n| 1 |", "a\n1", 1, id="one-column"),
        pytest.param("| a \\| b | c<br>d |\n|---|---|", "a | b\tc d", 1, id="pipe-and-break"),
        pytest.param(
            "<table>\n<tr><th>Step</th><th>Owner</th></tr>\n"
            "<tr><td>Drain<br>queue</td><td>A&amp;B</td></tr>\n</table>",
            "Step\tOwner\nDrain queue\tA&B",
            1,
            id="html",
        ),
        pytest.param(
            "<table><tr><th>n</th></tr><tr><td>a*b*c __x__ $y_1$</td></tr></table>",
            "n\na*b*c __x__ $y_1$",
            1,
            id="html-text-is-not-markdown",
        ),
    ],
)
def test_tables(markdown: str, content: str, header_rows: int) -> None:
    before, table, after = markdown_blocks(f"Before.\n\n{markdown}\n\nAfter.")

    assert (before.content, table.kind, after.content) == ("Before.", "table", "After.")
    assert table.content == content
    assert table.metadata["header_rows"] == header_rows
    assert table.metadata["rows"] == len(content.splitlines())
    assert table.metadata["columns"] == len(content.splitlines()[0].split("\t"))


def test_an_empty_table_is_left_out_and_an_unclosed_one_keeps_its_text() -> None:
    assert _kinds("|  |  |\n|---|---|\n|  |  |") == []
    assert _kinds("<table>\nlost cell\n\nAfter.")[-1] == ("paragraph", "After.")
    assert "lost cell" in _kinds("<table>\nlost cell\n\nAfter.")[0][1]


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("**bold**, *it*, ***both***, ~~old~~ and _this_", "bold, it, both, old and this"),
        ("**W**ord and **a *b* c**", "Word and a b c"),
        ("max_input_bytes, __init__ and 2 * 3 * 4", "max_input_bytes, __init__ and 2 * 3 * 4"),
        ("`a_*b*_c` and `` `x` ``", "a_*b*_c and  `x`"),
        ("$x_i * y_j$ costs $5 or $6", "$x_i * y_j$ costs $5 or $6"),
        (r"\*not\* a \_mark\_ \\alpha", r"*not* a _mark_ \alpha"),
        ("[Guide](https://example.com/a_(b)) ![Plan](plan.png)", "Guide Plan"),
        ("a &lt; b<br>c [^2]", "a < b\nc [2]"),
    ],
)
def test_inline_markup_goes_and_words_stay(markdown: str, text: str) -> None:
    assert plain_text(markdown) == text


def test_private_use_characters_in_a_file_never_stand_for_other_text() -> None:
    assert plain_text("`code` \ue0000\ue001 \ue0007\ue001") == "code 0 7"


def test_elements_get_unique_ids_and_the_callers_facts() -> None:
    elements = markdown_elements("# A\n\nb", source_id="page:3", metadata={"page": 3})

    assert [(element.id, element.metadata) for element in elements] == [
        ("page:3:0", {"level": 1, "page": 3}),
        ("page:3:1", {"page": 3}),
    ]


def test_text_of_elements_still_shows_headings_and_tables() -> None:
    markdown = "## Budget\n\n| Item | Cost |\n| --- | --- |\n| Hosting | 5 |\n\nTotal: 5"

    assert elements_text(markdown_elements(markdown, source_id="x")) == markdown


@pytest.mark.parametrize(
    "unit",
    [
        "*a ",
        "**a ",
        "_a ",
        "~~a ",
        "`a ",
        "$a ",
        "[a](",
        "<table>\n",
        "|a|\n|---|\n",
        "- a\n\n",
        ">",
        "<",
    ],
)
def test_repeated_markers_are_read_in_linear_time(unit: str) -> None:
    started = time.process_time()

    list(markdown_blocks(unit * 50_000))

    assert time.process_time() - started < 5
