"""An answer's ``[k]`` markers become ``[n]`` numbered by first appearance, in one piece or many."""

from __future__ import annotations

from itertools import combinations

import pytest

from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_runtime.application.chat.citations import (
    SNIPPET_LIMIT,
    CitationNumbering,
    citation_record,
    snippet,
)
from harborrag_runtime.observability.chat_telemetry import CitationCheck

pytestmark = pytest.mark.unit

PASSAGES = tuple(
    RetrievalResult(
        id=f"chk_{index}",
        text=f"passage {index}",
        score=0.5,
        metadata={"document_id": f"doc_{index}", "document_title": f"Doc {index}"},
    )
    for index in range(1, 4)
)
ANSWER = (
    "B [2], A [1], B again [2], none [7] or [0], code a[12345], both [1, 3] and [2–3] and [5, 6]."
)


def _numbered(pieces: list[str]) -> tuple[str, CitationNumbering]:
    numbering = CitationNumbering(PASSAGES)
    text = "".join(numbering.feed(piece) for piece in pieces) + numbering.finish()
    return text, numbering


def test_markers_are_numbered_by_first_appearance_and_invented_ones_dropped() -> None:
    """Reuse the first assigned number when a passage is cited again."""
    text, numbering = _numbered([ANSWER])

    assert text == (
        "B [1], A [2], B again [1], none  or [0], code a[12345], both [2][3] and [1][3] and ."
    )
    assert [(c.n, c.chunk_id) for c in numbering.citations()] == [
        (1, "chk_2"),
        (2, "chk_1"),
        (3, "chk_3"),
    ]


def test_invented_markers_are_removed_from_the_text_and_counted() -> None:
    """Count each discarded marker once."""
    text, numbering = _numbered([ANSWER])

    assert "[7]" not in text
    assert "[5, 6]" not in text
    assert numbering.dropped == 2


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Ours [1]. Not ours [2].", "Ours [1]. Not ours ."),
        ("Ours [1]. Not ours[2].", "Ours [1]. Not ours."),
    ],
    ids=["after-a-space", "glued-to-a-word"],
)
def test_a_citation_to_a_passage_outside_the_allowed_source_scopes_is_dropped(
    answer: str, expected: str
) -> None:
    """Exclude a foreign passage even if it survived retrieval."""
    passages = (
        RetrievalResult(
            id="chk_own",
            text="own-project passage",
            score=0.5,
            metadata={"document_id": "doc_own", "document_title": "Own", "source_scope_id": "a"},
        ),
        RetrievalResult(
            id="chk_foreign",
            text="foreign-project passage",
            score=0.5,
            metadata={
                "document_id": "doc_foreign",
                "document_title": "Foreign",
                "source_scope_id": "b",
            },
        ),
    )
    numbering = CitationNumbering(passages, allowed_source_scopes=frozenset({"a"}))

    text = numbering.feed(answer) + numbering.finish()

    assert text == expected
    assert "foreign-project passage" not in text
    assert "Foreign" not in text
    assert [c.chunk_id for c in numbering.citations()] == ["chk_own"]
    assert numbering.dropped == 1


def test_a_marker_split_across_pieces_is_held_back_until_it_closes() -> None:
    """Delay incomplete markers until their closing bracket."""
    numbering = CitationNumbering(PASSAGES)

    shown = [numbering.feed("see ["), numbering.feed("3"), numbering.feed("] and [")]
    rest = numbering.finish()

    assert shown == ["see", "", " [1] and"]
    assert rest == " ["


def test_a_marker_longer_than_the_old_40_char_hold_window_is_still_caught() -> None:
    """An invented marker with many items must not leak just because it is long."""
    passages = PASSAGES[:2]
    answer = "Refs [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]."
    whole = CitationNumbering(passages)
    whole_text = whole.feed(answer) + whole.finish()

    streamed = CitationNumbering(passages)
    streamed_text = "".join(streamed.feed(char) for char in answer) + streamed.finish()

    assert streamed_text == whole_text == "Refs ."
    assert streamed.dropped == whole.dropped == 1


def test_an_unclosed_marker_preserves_every_fragment_until_finish() -> None:
    """Keep incomplete markers intact even across many small chunks."""
    numbering = CitationNumbering(PASSAGES)
    assert numbering.feed("See [") == "See"
    for _ in range(40_000):
        assert numbering.feed("1, ") == ""
    assert numbering.finish() == " [" + "1, " * 40_000
    assert numbering.finish() == ""


def test_a_nested_open_bracket_does_not_get_swallowed_by_the_held_one() -> None:
    """A "[" that arrives while another is already held must start its own marker."""
    whole = CitationNumbering(PASSAGES)
    whole_text = whole.feed("[[7]]") + whole.finish()

    streamed = CitationNumbering(PASSAGES)
    streamed_text = streamed.feed("[") + streamed.feed("[7]]") + streamed.finish()

    assert streamed_text == whole_text == "[]"
    assert streamed.dropped == whole.dropped == 1


def test_a_backtick_run_split_by_the_held_bracket_boundary_still_toggles_once() -> None:
    """The code-fence delimiter that resolves a held bracket must not be cut in half."""
    passages = PASSAGES[:1]
    answer = "[9``[1]``"  # an invented [9] releases right where a ``-code span opens

    whole = CitationNumbering(passages)
    whole_text = whole.feed(answer) + whole.finish()

    streamed = CitationNumbering(passages)
    streamed_text = streamed.feed("[") + streamed.feed("9``[1]``") + streamed.finish()

    assert streamed_text == whole_text
    assert streamed.dropped == whole.dropped


def test_every_split_into_up_to_three_pieces_gives_the_same_text() -> None:
    """Compare whole and streamed answers at every pair of split points."""
    whole = _numbered([ANSWER])[0]
    cuts = range(len(ANSWER) + 1)

    for first, second in combinations(cuts, 2):
        pieces = [ANSWER[:first], ANSWER[first:second], ANSWER[second:]]
        assert _numbered(pieces)[0] == whole, (first, second)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("See also [9].", "See also ."),
        ("See also [10].", "See also ."),
        ("The capital[9].", "The capital."),
        ("首都[9]。", "首都。"),
        ("See also [5, 10].", "See also ."),
        ("Both [1, 9] and [9, 8] apply.", "Both  and  apply."),
        ("Range [1-3] here.", "Range [1][2][3] here."),
        ("Too wide [1-300].", "Too wide [1-300]."),
    ],
)
def test_lists_and_ranges_are_split_only_when_every_number_names_a_passage(
    answer: str, expected: str
) -> None:
    """Validate an entire group before assigning any citation numbers."""
    numbering = CitationNumbering(PASSAGES)

    assert numbering.feed(answer) + numbering.finish() == expected


def test_an_answer_without_passages_cites_nothing() -> None:
    """Avoid creating citations without evidence."""
    numbering = CitationNumbering(())

    assert numbering.feed("Your name is A [1].") + numbering.finish() == "Your name is A ."
    assert numbering.citations() == ()
    assert numbering.dropped == 1


def test_a_snippet_is_collapsed_and_bounded() -> None:
    """Collapse whitespace and enforce the snippet limit."""
    long = "word " * 200

    assert snippet("  two\n\nlines ") == "two lines"
    assert len(snippet(long)) <= SNIPPET_LIMIT
    assert snippet(long).endswith("…")


def test_a_citation_names_its_document_and_locates_it_when_it_can() -> None:
    """Keep page provenance while removing sensitive URL parameters."""
    result = RetrievalResult(
        id="chk_1",
        text="text",
        score=0.5,
        metadata={
            "document_id": "doc_1",
            "citation_locator": {"uri": "https://example.test/a?secret=1", "page_start": 4},
        },
    )

    citation = citation_record(1, result)

    assert (citation.title, citation.url, citation.page) == (
        "doc_1",
        "https://example.test/a",
        4,
    )


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("A [1] and C [3], released in [2024].", CitationCheck.PASSED),
        ("A [1] scores within [0, 1].", CitationCheck.PASSED),
        ("A [1] and a passage that does not exist [7].", CitationCheck.PARTIAL),
        ("No markers at all.", CitationCheck.FAILED),
        ("Only a year [2024].", CitationCheck.FAILED),
    ],
)
def test_check_judges_whether_the_answer_cites_its_passages(
    answer: str, expected: CitationCheck
) -> None:
    """Distinguish complete and partial citation coverage."""
    _, numbering = _numbered([answer])

    assert numbering.check() is expected


def test_check_is_none_when_there_were_no_passages_to_cite() -> None:
    """Skip citation scoring for an answer without evidence."""
    numbering = CitationNumbering(())
    numbering.feed("A refusal with a stray [1].")
    numbering.finish()

    assert numbering.check() is None
