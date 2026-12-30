"""Citations report the sources the answer used, not the ones retrieval returned.

Retrieval always hands back its top-k, so every answer came back with a full
set of citations -- including "Your name is Alex.", which used none of them. A
client rendering that list shows five unrelated documents as the evidence for
an answer that never touched them.

The model is told to cite what it uses as ``[N]``, and it does: a corpus
question marks four sources, a conversational one marks none.
"""

from __future__ import annotations

import json

import pytest

from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_runtime.application.chat.citations import citation_record
from harborrag_runtime.application.chat.presenters import (
    citation_data,
    citation_marker,
    cited_results,
)
from harborrag_runtime.testing.chat_fakes import tenant_reader

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""


def _results(count: int) -> tuple[RetrievalResult, ...]:
    return tuple(
        RetrievalResult(
            id=f"chunk-{index}",
            text=f"body {index}",
            score=0.9,
            metadata={"document_id": f"doc-{index}"},
        )
        for index in range(1, count + 1)
    )


def test_only_the_marked_sources_are_returned() -> None:
    """Return only the sources the answer marked, in retrieval order."""
    results = _results(4)
    answer = f"Grounded in {citation_marker(1, results[0])} and {citation_marker(3, results[2])}."
    used = cited_results(answer, results)

    assert [result.id for result in used] == ["chunk-1", "chunk-3"]


def test_citation_data_carries_no_passage_content() -> None:
    """Citation data omits the passage text."""
    assert "content" not in citation_data(_results(1)[0])


def test_only_the_server_generated_readable_marker_is_accepted() -> None:
    """Accept only the server-built marker, so a forged readable marker cites nothing."""
    results = list(_results(3))
    results[1].metadata.update(
        {
            "document_title": "Deployment Guide",
            "section_path": ["Operations", "Rollback policy"],
        }
    )
    marker = citation_marker(2, results[1])

    used = cited_results(f"Supported {marker}; forged [Source 1: Overview].", results)

    assert [result.id for result in used] == ["chunk-2"]


def test_an_answer_that_marks_nothing_cites_nothing() -> None:
    """The 'what is my name?' case: answered from the conversation."""
    assert cited_results("Your name is Alex.", _results(5)) == ()


def test_legacy_plain_marker_is_not_readable_provenance() -> None:
    """A plain legacy [Source N] marker cites nothing."""
    assert cited_results("Grounded in [Source 1].", _results(1)) == ()


def test_markers_are_deduplicated_and_kept_in_retrieval_order() -> None:
    """A source cited three times is still one citation, ordered by retrieval."""
    results = _results(3)
    first = citation_marker(1, results[0])
    third = citation_marker(3, results[2])
    used = cited_results(f"{third} then {first} then {third} again.", results)

    assert [result.id for result in used] == ["chunk-1", "chunk-3"]


@pytest.mark.parametrize("answer", ["See [Source 9].", "See [Source 0].", "See [Source -1]."])
def test_out_of_range_markers_are_ignored(answer: str) -> None:
    """A hallucinated index must not raise and must not cite the wrong document."""
    assert cited_results(answer, _results(3)) == ()


def test_no_results_means_no_citations_whatever_the_answer_says() -> None:
    """An answer cannot cite sources when retrieval returned none."""
    assert cited_results("Confidently citing [Source 1].", ()) == ()


def test_oversized_source_number_is_ignored_without_raising() -> None:
    """A huge source number is ignored and does not raise."""
    answer = f"Unsupported [Source {'9' * 5_000}]."

    assert cited_results(answer, _results(1)) == ()


def test_citation_data_includes_readable_document_section_and_location() -> None:
    """Citation data carries the document title, section path and line range."""
    result = RetrievalResult(
        id="chunk-1",
        text="body",
        score=0.9,
        metadata={
            "document_id": "doc-1",
            "document_title": "Deployment Guide",
            "section_path": ["Operations", "Rollback policy"],
            "citation_locator": {"start_line": 40, "end_line": 46},
        },
    )

    assert citation_data(result) == {
        "document_id": "doc-1",
        "chunk_id": "chunk-1",
        "score": 0.9,
        "document_title": "Deployment Guide",
        "section_path": ("Operations", "Rollback policy"),
        "location": "lines 40–46",
    }
    assert citation_marker(1, result) == "[1]"


def test_citation_uses_source_page_when_heading_and_range_are_missing() -> None:
    """Fall back to the source page URL, without query or fragment, and drop unsafe URIs."""
    result = RetrievalResult(
        id="chunk-1",
        text="body",
        score=0.9,
        metadata={
            "document_id": "doc-1",
            "document_title": "Project Charter",
            "citation_locator": {"uri": "https://example.com/wiki/pages/123?token=private#section"},
        },
    )

    assert citation_data(result)["location"] == "https://example.com/wiki/pages/123"
    result.metadata["citation_locator"] = {"uri": "javascript:alert(1)"}
    assert "location" not in citation_data(result)


@pytest.mark.parametrize(
    "page",
    [
        "https://wiki.example.test/pages/viewpage.action?pageId=42",
        "https://example.sharepoint.com/sites/a/_layouts/15/Doc.aspx?sourcedoc=%7B1%7D&file=a.docx",
    ],
    ids=["confluence-data-center", "sharepoint-office"],
)
def test_a_citation_link_keeps_the_query_that_names_the_page(page: str) -> None:
    """Without it, every such citation would open the same address and no page."""
    result = _results(1)[0]
    result.metadata["citation_locator"] = {"uri": f"{page}&token=private#section"}

    assert citation_record(1, result).url == page
    assert citation_data(result)["location"] == page


def test_public_readable_metadata_is_bounded_and_control_characters_are_removed() -> None:
    """Title and section path are length-bounded and stripped of control characters."""
    result = RetrievalResult(
        id="chunk-1",
        text="body",
        score=0.9,
        metadata={
            "document_id": "doc-1",
            "document_title": "\u202e" + "T" * 1_000,
            "section_path": ["\u2066" + "S" * 1_000] * 100,
        },
    )

    citation = citation_data(result)

    assert len(citation["document_title"]) == 256
    assert "\u202e" not in citation["document_title"]
    assert len(citation["section_path"]) == 16
    assert all(len(part) == 128 for part in citation["section_path"])


@pytest.mark.asyncio
async def test_completion_reports_only_the_sources_the_answer_cited() -> None:
    """End to end: the response's citations match the answer, not the retrieval."""
    from harborrag_runtime.application.chat import (
        ChatApplicationService,
        ChatExecutionOptions,
    )
    from harborrag_runtime.config.settings import RuntimeSettings
    from harborrag_runtime.memory import ConversationIdentity
    from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
    from harborrag_runtime.testing.chat_fakes import (
        ChatScript,
        FakeChatFacade,
        FakeRetrievalFacade,
        FakeRuntime,
    )

    identity = ConversationIdentity("ACME", "reader-1", "session-1", "reader-1")
    memory = InMemoryConversationMemory()
    await memory.create(identity)
    service = ChatApplicationService(
        lambda: FakeRuntime(  # type: ignore[arg-type]
            FakeChatFacade(ChatScript(answer="Grounded in [2].")), FakeRetrievalFacade(_results(3))
        ),
        RuntimeSettings(),
        memory=memory,
    )

    response = await service.complete(
        "What does the policy say?",
        tenant_id="ACME",
        principal_id="reader-1",
        options=ChatExecutionOptions(
            access=READER_ACCESS, session_id="session-1", user_id="reader-1"
        ),
    )

    assert response.data["answer"] == "Grounded in [1]."
    assert [(c["n"], c["chunk_id"]) for c in response.data["citations"]] == [(1, "chunk-2")]
    assert response.data["citations"][0]["snippet"] == "body 2"
    messages = await memory.recent_messages(identity, limit=2)
    assert json.loads(messages[-1].citations_json) == response.data["citations"]
