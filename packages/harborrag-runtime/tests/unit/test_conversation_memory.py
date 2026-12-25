"""Tests for bounded runtime conversation memory."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from harborrag_runtime.memory import (
    ConversationHistoryRepository,
    ConversationIdentity,
    ConversationMessage,
    ConversationRole,
    ConversationTurn,
)
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory


@pytest.mark.asyncio
async def test_memory_isolates_identity_and_bounds_history() -> None:
    memory = InMemoryConversationMemory(max_sessions=2, max_turns=2)
    first = ConversationIdentity("tenant", "principal", "session-1", "user")
    second = ConversationIdentity("tenant", "principal", "session-2", "user")

    await memory.create(first)

    await memory.append(
        first,
        ConversationTurn("old", "old answer"),
    )
    await memory.append(first, ConversationTurn("middle", "middle answer"))
    await memory.append(first, ConversationTurn("new", "new answer"))

    assert [turn.user_content for turn in await memory.recent(first)] == ["middle", "new"]
    assert await memory.recent(second) == ()


@pytest.mark.asyncio
async def test_memory_evicts_least_recently_used_session_and_clears() -> None:
    memory = InMemoryConversationMemory(max_sessions=2)
    identities = [
        ConversationIdentity("tenant", "principal", f"session-{index}", "user")
        for index in range(3)
    ]
    for identity in identities:
        await memory.create(identity)
        await memory.append(identity, ConversationTurn(identity.session_id, "answer"))

    assert await memory.recent(identities[0]) == ()
    assert await memory.recent(identities[2])
    await memory.clear(identities[2])
    assert await memory.recent(identities[2]) == ()


@pytest.mark.parametrize(
    ("max_sessions", "max_turns"),
    [(0, 1), (1, 0)],
)
def test_memory_rejects_non_positive_bounds(max_sessions: int, max_turns: int) -> None:
    with pytest.raises(ValueError, match="bounds must be positive"):
        InMemoryConversationMemory(max_sessions=max_sessions, max_turns=max_turns)


@pytest.mark.asyncio
async def test_memory_validates_operations_on_unknown_sessions() -> None:
    memory = InMemoryConversationMemory()
    identity = ConversationIdentity("tenant", "principal", "session", "user")

    assert await memory.exists(identity) is False
    with pytest.raises(ValueError, match="session does not exist"):
        await memory.append(identity, ConversationTurn("question", "answer"))
    with pytest.raises(ValueError, match="limit must be positive"):
        await memory.recent(identity, limit=0)
    await memory.clear(identity)
    await memory.create(identity)
    await memory.create(identity)
    assert await memory.exists(identity) is True


@pytest.mark.asyncio
async def test_eviction_drops_the_session_state_with_the_session() -> None:
    memory = InMemoryConversationMemory(max_sessions=1)
    first = ConversationIdentity("tenant", "principal", "first-session", "user")
    second = ConversationIdentity("tenant", "principal", "second-session", "user")

    await memory.create(first)
    assert await memory.exists(first) is True

    await memory.create(second)
    assert await memory.exists(second) is True
    assert await memory.exists(first) is False
    assert memory._state.keys() == {second}


def _message(message_id: str, role: ConversationRole, content: str) -> ConversationMessage:
    return ConversationMessage(message_id, role, content, datetime.now(UTC))


@pytest.mark.asyncio
async def test_in_memory_messages_round_trip_and_derive_turns() -> None:
    """A blank assistant stub stays in raw history without displacing the completed answer.

    The blank assistant stub stays in raw history but does not displace the completed answer in the
    derived conversation-turn view.
    """
    memory = InMemoryConversationMemory()
    identity = ConversationIdentity("tenant", "principal", "session", "user")
    await memory.create(identity)
    messages = (
        _message("m-1", "user", "q-1"),
        _message(
            "m-2",
            "assistant",
            "",
        ),
        _message("m-3", "tool", "result"),
        _message("m-4", "assistant", "a-1"),
    )
    await memory.append_messages(identity, messages)
    await memory.append(identity, ConversationTurn("q-2", "a-2"))

    stored = await memory.recent_messages(identity, limit=10)
    assert stored[:4] == messages
    assert [m.role for m in stored[4:]] == ["user", "assistant"]
    assert stored[4].message_id.startswith("msg_")
    assert await memory.recent_messages(identity, limit=1) == stored[-1:]
    assert await memory.recent(identity, limit=5) == (
        ConversationTurn("q-1", "a-1"),
        ConversationTurn("q-2", "a-2"),
    )
    await memory.clear_messages(identity)
    assert await memory.recent_messages(identity, limit=10) == ()
    assert await memory.recent(identity) == ()


@pytest.mark.asyncio
async def test_in_memory_messages_after_pages_and_rejects_unknown_cursor() -> None:
    memory = InMemoryConversationMemory()
    identity = ConversationIdentity("tenant", "principal", "session", "user")
    await memory.create(identity)
    await memory.append_messages(
        identity, tuple(_message(f"m-{i}", "user", str(i)) for i in range(5))
    )

    first = await memory.messages_after(identity, after_message_id=None, limit=2)
    assert [m.message_id for m in first] == ["m-0", "m-1"]
    second = await memory.messages_after(identity, after_message_id="m-1", limit=2)
    assert [m.message_id for m in second] == ["m-2", "m-3"]
    assert await memory.messages_after(identity, after_message_id="m-4", limit=2) == ()
    with pytest.raises(ValueError, match="unknown conversation message cursor"):
        await memory.messages_after(identity, after_message_id="nope", limit=2)
    with pytest.raises(ValueError, match="limit must be positive"):
        await memory.recent_messages(identity, limit=0)


@pytest.mark.asyncio
async def test_in_memory_message_bound_is_two_messages_per_turn() -> None:
    memory = InMemoryConversationMemory(max_turns=1)
    identity = ConversationIdentity("tenant", "principal", "session", "user")
    await memory.create(identity)
    await memory.append(identity, ConversationTurn("old", "old answer"))
    await memory.append(identity, ConversationTurn("new", "new answer"))

    assert [m.content for m in await memory.recent_messages(identity, limit=10)] == [
        "new",
        "new answer",
    ]
    with pytest.raises(ValueError, match="session does not exist"):
        await memory.append_messages(
            ConversationIdentity("tenant", "principal", "other", "user"),
            (_message("x", "user", "x"),),
        )
    with pytest.raises(ValueError, match="bounds must be positive"):
        InMemoryConversationMemory(max_messages=0)


def test_in_memory_memory_satisfies_the_history_repository_protocol() -> None:
    repository: ConversationHistoryRepository = InMemoryConversationMemory()
    assert isinstance(repository, InMemoryConversationMemory)


@pytest.mark.asyncio
async def test_an_appended_turn_keeps_its_answers_fingerprint_and_citations() -> None:
    """A turn reads back as it was appended, with what decides who may read its answer."""
    memory = InMemoryConversationMemory()
    identity = ConversationIdentity("tenant", "principal", "session-1", "user")
    turn = ConversationTurn(
        "question", "answer", "a1" * 32, citations_json='[{"document_id": "document-1"}]'
    )
    await memory.create(identity)

    await memory.append(identity, turn)

    assert await memory.recent(identity) == (turn,)
