"""Titles appear after persisted exchanges and never overwrite a manual edit."""

from __future__ import annotations

import pytest

from harborrag_core.domain.identity import DEFAULT_USER
from harborrag_runtime.application.chat import ChatApplicationService, ChatExecutionOptions
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import ConversationIdentity
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.testing.chat_fakes import (
    ChatScript,
    FakeChatFacade,
    FakeRetrievalFacade,
    FakeRuntime,
    tenant_reader,
)

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""

IDENTITY = ConversationIdentity("ACME", "reader", "session-title", DEFAULT_USER)
OPTIONS = ChatExecutionOptions(access=READER_ACCESS, session_id=IDENTITY.session_id)


async def setup(chat: FakeChatFacade):
    """Build a chat service over in-memory memory with one session, and return both."""
    memory = InMemoryConversationMemory()
    await memory.create(IDENTITY)
    runtime = FakeRuntime(chat, FakeRetrievalFacade())
    service = ChatApplicationService(lambda: runtime, RuntimeSettings(), memory=memory)
    return service, memory


@pytest.mark.asyncio
async def test_title_is_generated_after_first_exchange_and_stays_stable():
    """Title generation makes no additional model call."""
    chat = FakeChatFacade()
    service, memory = await setup(chat)
    assert await memory.get_title(IDENTITY) is None
    first = await service.complete(
        "  Explain   the release policy  ",
        tenant_id="ACME",
        principal_id="reader",
        options=OPTIONS,
    )
    second = await service.complete(
        "A completely different question",
        tenant_id="ACME",
        principal_id="reader",
        options=OPTIONS,
    )
    assert first.ok and second.ok
    assert await memory.get_title(IDENTITY) == "Explain the release policy"
    assert len(chat.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", ["Manual title", ""])
async def test_manual_rename_or_clear_wins_before_generation(manual):
    """A manual rename or clear made before the first turn is kept after the turn."""
    service, memory = await setup(FakeChatFacade())
    await memory.rename_conversation(IDENTITY, title=manual)
    result = await service.complete(
        "First question", tenant_id="ACME", principal_id="reader", options=OPTIONS
    )
    assert result.ok
    assert await memory.get_title(IDENTITY) == (manual or None)


@pytest.mark.asyncio
async def test_failed_generation_leaves_the_conversation_unnamed():
    """A failed turn leaves the conversation without a title."""
    service, memory = await setup(FakeChatFacade(ChatScript(failure=RuntimeError("unavailable"))))
    result = await service.complete(
        "First question", tenant_id="ACME", principal_id="reader", options=OPTIONS
    )
    assert not result.ok
    assert await memory.get_title(IDENTITY) is None
