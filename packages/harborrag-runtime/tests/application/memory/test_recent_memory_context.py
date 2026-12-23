"""Public context retains three complete exchanges without auxiliary model calls."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection

import pytest

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.ports.conversation import ConversationMessage, new_message_id
from harborrag_core.schemas.ids import DocumentId, TenantId
from harborrag_core.security.context import AccessScope
from harborrag_runtime.application.memory.context import recent_memory_context
from harborrag_runtime.memory.messages import AnswerReader
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory

pytestmark = pytest.mark.unit

IDENTITY = MemoryIdentity("ACME", "reader", "alice", "session")
SCOPE = AccessScope.whole_tenant(TenantId("ACME"))
FINGERPRINT = SCOPE.fingerprint()
"""The reader's scope fingerprint now; an answer stored under it is replayed."""
OTHER_FINGERPRINT = "b2" * 32
REMOVED = DocumentId("document-removed")
"""The only document the reader cannot read now."""


async def _readable(
    scope: AccessScope, document_ids: Collection[DocumentId]
) -> frozenset[DocumentId]:
    """Return every document asked about but ``REMOVED``."""
    return frozenset(document_ids) - {REMOVED}


READER = AnswerReader(SCOPE, _readable)


def _question(content: str) -> ConversationMessage:
    """Return a user's question."""
    return ConversationMessage(
        message_id=new_message_id(), role="user", content=content, created_at=utc_now()
    )


def _answer(
    content: str,
    *,
    partial: bool = False,
    fingerprint: str | None = FINGERPRINT,
    cited: DocumentId | None = None,
) -> ConversationMessage:
    """Return an assistant answer stored under ``fingerprint`` that cites ``cited``."""
    citations = [] if cited is None else [{"n": 1, "document_id": cited}]
    return ConversationMessage(
        message_id=new_message_id(),
        role="assistant",
        content=content,
        created_at=utc_now(),
        partial=partial,
        access_fingerprint=fingerprint,
        citations_json=json.dumps(citations),
    )


@pytest.mark.asyncio
async def test_only_latest_three_complete_exchanges_enter_context() -> None:
    """Only the newest three exchanges are replayed; every message stays stored."""
    memory = InMemoryConversationMemory()
    await memory.create(IDENTITY.conversation())
    for index in range(5):
        await memory.append_messages(
            IDENTITY.conversation(),
            (_question(f"question-{index}"), _answer(f"answer-{index}")),
        )

    context = await recent_memory_context(memory, IDENTITY, "and next?", reader=READER)

    assert [message.content for message in context.messages] == [
        "question-2",
        "answer-2",
        "question-3",
        "answer-3",
        "question-4",
        "answer-4",
    ]
    assert len(await memory.recent_messages(IDENTITY.conversation(), limit=20)) == 10
    assert context.standalone_query == "and next?"


@pytest.mark.asyncio
async def test_partial_and_unmatched_messages_do_not_displace_completed_exchanges() -> None:
    """Partial answers and an unanswered question leave the completed exchange in the window."""
    memory = InMemoryConversationMemory(max_messages=100)
    await memory.create(IDENTITY.conversation())
    complete = (_question("complete question"), _answer("complete answer"))
    await memory.append_messages(IDENTITY.conversation(), complete)
    for index in range(20):
        await memory.append_messages(
            IDENTITY.conversation(),
            (_question(f"interrupted-{index}"), _answer("partial", partial=True)),
        )
    await memory.append_messages(IDENTITY.conversation(), (_question("unanswered"),))

    context = await recent_memory_context(memory, IDENTITY, "now", reader=READER)

    assert context.messages == complete


@pytest.mark.asyncio
async def test_exchanges_whose_answer_is_withheld_are_left_out_whole() -> None:
    """An answer the reader may not see now never enters the context.

    It is stored under another fingerprint, or under none, or cites a document the reader
    cannot read now. Its question goes with it, and the exchange the reader may still see
    stays.

    Mutants killed: the window read without the fingerprint check; a missing fingerprint
    treated as a match; the cited documents not looked up; the question kept alone, which
    models that need alternating turns refuse on every later turn of the session.
    """
    memory = InMemoryConversationMemory()
    await memory.create(IDENTITY.conversation())
    exchanges = (
        (_question("before access control"), _answer("legacy answer", fingerprint=None)),
        (
            _question("before the change"),
            _answer("old answer", fingerprint=OTHER_FINGERPRINT),
        ),
        (
            _question("before the removal"),
            _answer("answer about a removed document", cited=REMOVED),
        ),
        (
            _question("after the change"),
            _answer("current answer", cited=DocumentId("document-1")),
        ),
    )
    for exchange in exchanges:
        await memory.append_messages(IDENTITY.conversation(), exchange)

    context = await recent_memory_context(memory, IDENTITY, "now", reader=READER)

    assert [message.content for message in context.messages] == [
        "after the change",
        "current answer",
    ]


@pytest.mark.asyncio
async def test_empty_history_needs_no_memory_model() -> None:
    """A session with no history replays nothing and searches the question as asked."""
    memory = InMemoryConversationMemory()
    await memory.create(IDENTITY.conversation())
    context = await recent_memory_context(memory, IDENTITY, "first question", reader=READER)
    assert context.messages == ()
    assert context.standalone_query == "first question"


@pytest.mark.asyncio
async def test_history_failure_returns_empty_context_without_logging_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A history store failure gives an empty window and a log without message text."""

    class BrokenMemory(InMemoryConversationMemory):
        async def recent_complete_messages(self, identity, *, limit=3):
            raise RuntimeError("private message content")

    context = await recent_memory_context(
        BrokenMemory(), IDENTITY, "secret question", reader=READER
    )
    assert context.messages == ()
    assert context.standalone_query == "secret question"
    (record,) = caplog.records
    assert record.__dict__["event"] == "memory.context_unavailable"
    assert record.levelno == logging.WARNING
    assert record.__dict__["error_type"] == "RuntimeError"
    assert (record.__dict__["tenant_id"], record.__dict__["session_id"]) == ("ACME", "session")
    assert "private message content" not in caplog.text
    assert "secret question" not in caplog.text


@pytest.mark.asyncio
async def test_permission_store_outage_returns_empty_context() -> None:
    """Answers that cannot be checked against the permission store are not replayed.

    Mutant killed: the outage taken for "nothing is withheld", which replays every answer.
    """

    async def unavailable(
        scope: AccessScope, document_ids: Collection[DocumentId]
    ) -> frozenset[DocumentId]:
        raise HarborAuthorizationUnavailableError

    memory = InMemoryConversationMemory()
    await memory.create(IDENTITY.conversation())
    await memory.append_messages(
        IDENTITY.conversation(),
        (_question("question"), _answer("answer", cited=DocumentId("document-1"))),
    )

    context = await recent_memory_context(
        memory, IDENTITY, "now", reader=AnswerReader(SCOPE, unavailable)
    )

    assert context.messages == ()
