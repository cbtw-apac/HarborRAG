"""Public chat searches raw queries and replays its fixed recent history."""

from __future__ import annotations

import logging

import pytest

from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_runtime.application.chat import ChatApplicationService, ChatExecutionOptions
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import ConversationIdentity
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.testing.chat_fakes import (
    FakeChatFacade,
    FakeRetrievalFacade,
    FakeRuntime,
    replayed,
    tenant_reader,
)

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""

IDENTITY = ConversationIdentity("ACME", "reader-1", "session-1", "reader-1")
OPTIONS = ChatExecutionOptions(access=READER_ACCESS, session_id="session-1", user_id="reader-1")


class FailingHistory(InMemoryConversationMemory):
    """Conversation memory stand-in whose history read always fails."""

    async def recent_complete_messages(self, identity, *, limit=3):
        """Raise as a down memory store would."""
        raise RuntimeError("memory store is down")


def _result(text: str) -> RetrievalResult:
    return RetrievalResult(
        id="chunk-1",
        text=text,
        score=0.9,
        metadata={"document_id": "document:handbook"},
    )


async def _service(
    runtime: FakeRuntime,
    memory: InMemoryConversationMemory | None = None,
) -> ChatApplicationService:
    store = memory or InMemoryConversationMemory()
    await store.create(IDENTITY)
    return ChatApplicationService(
        lambda: runtime,  # type: ignore[arg-type]  # the fake runtime stands in for the SDK
        RuntimeSettings(),
        memory=store,
    )


@pytest.mark.asyncio
async def test_retrieval_searches_the_raw_follow_up() -> None:
    """Retrieval searches the follow-up question as the user typed it."""
    retrieval = FakeRetrievalFacade((_result("The Platform team owns releases."),))
    runtime = FakeRuntime(FakeChatFacade(), retrieval)
    service = await _service(runtime)

    response = await service.complete(
        "and who owns it?",
        tenant_id="ACME",
        principal_id="reader-1",
        options=OPTIONS,
    )

    assert response.ok is True
    assert retrieval.request is not None
    assert retrieval.request.query == "and who owns it?"


@pytest.mark.asyncio
async def test_the_user_still_sees_their_own_question_in_the_prompt() -> None:
    """The fixed policy does not rewrite the question."""
    chat = FakeChatFacade()
    runtime = FakeRuntime(chat, FakeRetrievalFacade((_result("The Platform team owns releases."),)))
    service = await _service(runtime)

    await service.complete(
        "and who owns it?",
        tenant_id="ACME",
        principal_id="reader-1",
        options=OPTIONS,
    )

    prompt = str(chat.requests[0].messages[-1].content)
    assert "Question: and who owns it?" in prompt
    assert chat.requests[0].metadata.retrieval_query == "and who owns it?"


@pytest.mark.asyncio
async def test_retrieval_uses_the_raw_question_when_nothing_was_rewritten() -> None:
    """With no rewrite, retrieval searches the raw question."""
    retrieval = FakeRetrievalFacade((_result("It ships weekly."),))
    runtime = FakeRuntime(FakeChatFacade(), retrieval)
    service = await _service(runtime)

    await service.complete(
        "What is the release policy?",
        tenant_id="ACME",
        principal_id="reader-1",
        options=OPTIONS,
    )

    assert retrieval.request is not None
    assert retrieval.request.query == "What is the release policy?"


@pytest.mark.asyncio
async def test_a_memory_failure_answers_from_retrieval_instead_of_failing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A history read failure is logged and the turn still answers from retrieval."""
    retrieval = FakeRetrievalFacade((_result("It ships weekly."),))
    runtime = FakeRuntime(FakeChatFacade(), retrieval)
    service = await _service(runtime, FailingHistory())

    response = await service.complete(
        "What is the release policy?",
        tenant_id="ACME",
        principal_id="reader-1",
        options=OPTIONS,
    )

    assert response.ok is True
    assert retrieval.request is not None
    assert retrieval.request.query == "What is the release policy?"
    (record,) = [
        record
        for record in caplog.records
        if record.__dict__.get("event") == "memory.context_unavailable"
    ]
    assert record.levelno == logging.WARNING
    assert record.__dict__["session_id"] == "session-1"
    assert "What is the release policy?" not in caplog.text
    assert "memory store is down" not in caplog.text


@pytest.mark.asyncio
async def test_the_window_is_replayed_across_turns_in_order() -> None:
    """Earlier turns are replayed to the model in order on each new turn."""
    chat = FakeChatFacade()
    runtime = FakeRuntime(chat)
    service = await _service(runtime)

    for question in ("First", "Second", "Third"):
        await service.complete(
            question,
            tenant_id="ACME",
            principal_id="reader-1",
            options=OPTIONS,
        )

    third = replayed(chat.requests[2])
    assert third[:4] == ["First", "Hello", "Second", "Hello"]
    assert third[-1] == "Third"
