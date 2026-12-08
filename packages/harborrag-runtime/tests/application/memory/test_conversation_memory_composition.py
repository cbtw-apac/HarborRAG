"""Unit tests for conversation_memory() composition and its fallback logging."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_runtime.application.memory import conversation_memory
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory

pytestmark = pytest.mark.unit


def test_conversation_memory_uses_the_persistent_control_plane_backend() -> None:
    persistent = object()
    composition = SimpleNamespace(control_plane=SimpleNamespace(conversation_memory=persistent))

    assert conversation_memory(composition) is persistent


def test_conversation_memory_falls_back_to_in_memory_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    composition = SimpleNamespace(
        mode="test",
        control_plane=SimpleNamespace(conversation_memory=None),
    )

    with caplog.at_level("WARNING", logger="harborrag.runtime.application.memory.composition"):
        memory = conversation_memory(composition)

    assert isinstance(memory, InMemoryConversationMemory)
    assert [record.__dict__["event"] for record in caplog.records] == [
        "memory.conversation_memory_in_process"
    ]


def test_conversation_memory_falls_back_in_explicit_development_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    composition = SimpleNamespace(mode="development")

    with caplog.at_level("WARNING", logger="harborrag.runtime.application.memory.composition"):
        memory = conversation_memory(composition)

    assert isinstance(memory, InMemoryConversationMemory)
    assert caplog.records


def test_missing_persistent_memory_fails_closed_in_production() -> None:
    composition = SimpleNamespace(mode="production")

    with pytest.raises(HarborConfigurationError, match="persistent conversation_memory"):
        conversation_memory(composition)
