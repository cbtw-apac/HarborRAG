"""Completed turns derived from stored messages, and what each keeps of its answer."""

from datetime import UTC, datetime

from harborrag_core.ports.conversation import (
    ConversationMessage,
    ConversationTurn,
    turns_from_messages,
)


def test_completed_turns_skip_partial_and_empty_answers() -> None:
    now = datetime.now(UTC)
    messages = (
        ConversationMessage("u", "user", "question", now),
        ConversationMessage("empty", "assistant", "", now),
        ConversationMessage("partial", "assistant", "unfinished", now, partial=True),
        ConversationMessage("final", "assistant", "answer", now),
        ConversationMessage("next", "user", "next question", now),
        ConversationMessage("failed", "assistant", "interrupted", now, partial=True),
    )
    assert turns_from_messages(messages) == (ConversationTurn("question", "answer"),)


def test_a_turn_keeps_its_answers_fingerprint_and_citations() -> None:
    """A turn carries what decides who may read its answer.

    Mutants killed: the citations or the fingerprint left behind, so a turn whose answer
    cites a removed document looks as if it cited none.
    """
    now = datetime.now(UTC)
    citations = '[{"document_id": "document-1"}]'
    messages = (
        ConversationMessage("u", "user", "question", now),
        ConversationMessage(
            "a", "assistant", "answer", now, citations_json=citations, access_fingerprint="a1"
        ),
    )

    assert turns_from_messages(messages) == (
        ConversationTurn("question", "answer", "a1", citations_json=citations),
    )
