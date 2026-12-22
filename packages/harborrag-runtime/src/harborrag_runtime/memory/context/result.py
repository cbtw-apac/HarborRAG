"""The immutable conversation context of one chat turn."""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_core.ports.conversation import ConversationMessage


@dataclass(frozen=True, slots=True)
class MemoryContext:
    """The history one chat turn replays and the query it searches for.

    ``messages`` is the verbatim window to replay, oldest first, and excludes
    the question being answered. ``standalone_query`` is what retrieval
    searches for; chat passes the raw question through unchanged.
    """

    messages: tuple[ConversationMessage, ...]
    standalone_query: str
