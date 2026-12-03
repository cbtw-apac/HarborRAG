"""Conversation use cases for HarborRAG chat.

Messages, titles, turn locks, usage records, the conversation directory,
memory administration and erasure live in the submodules of this package.
``MemoryContext`` is the per-turn replay window that chat sends to the model.
"""

from __future__ import annotations

from harborrag_core.ports.conversation import (
    ConversationIdentity,
    ConversationMemory,
    ConversationRepository,
    ConversationSessions,
    ConversationTurn,
    new_session_id,
)

from .context import MemoryContext

__all__ = [
    "ConversationIdentity",
    "ConversationMemory",
    "ConversationRepository",
    "ConversationSessions",
    "ConversationTurn",
    "MemoryContext",
    "new_session_id",
]
