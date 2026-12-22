"""Conversation history for HarborRAG chat.

This package re-exports the conversation contracts from ``harborrag_core`` and
``MemoryContext``, the per-turn replay window that chat sends to the model.
Messages, titles, turn locks, usage records, the conversation directory, memory
administration and erasure live in its submodules.
"""

from __future__ import annotations

from harborrag_core.ports.conversation import (
    MAX_CONVERSATION_PAGE_LIMIT,
    MAX_CONVERSATION_TITLE_LENGTH,
    ConversationDirectory,
    ConversationHistoryRepository,
    ConversationIdentity,
    ConversationMemory,
    ConversationMessage,
    ConversationMessageStore,
    ConversationPage,
    ConversationRepository,
    ConversationRole,
    ConversationSessions,
    ConversationSummaryRow,
    ConversationTurn,
    decode_conversation_cursor,
    encode_conversation_cursor,
    new_message_id,
    new_session_id,
    normalize_conversation_title,
    turns_from_messages,
)
from harborrag_core.ports.memory import (
    Memory,
    MemoryOwner,
    MemoryQuery,
    MemoryRepository,
    MemoryScope,
    MemoryType,
)
from harborrag_core.ports.usage import (
    ModelUsageRecord,
    ModelUsageRepository,
    ModelUsageTotals,
    new_usage_id,
)
from harborrag_runtime.memory.context import MemoryContext

__all__ = [
    "MAX_CONVERSATION_PAGE_LIMIT",
    "MAX_CONVERSATION_TITLE_LENGTH",
    "ConversationDirectory",
    "ConversationHistoryRepository",
    "ConversationIdentity",
    "ConversationMemory",
    "ConversationMessage",
    "ConversationMessageStore",
    "ConversationPage",
    "ConversationRepository",
    "ConversationRole",
    "ConversationSessions",
    "ConversationSummaryRow",
    "ConversationTurn",
    "Memory",
    "MemoryContext",
    "MemoryOwner",
    "MemoryQuery",
    "MemoryRepository",
    "MemoryScope",
    "MemoryType",
    "ModelUsageRecord",
    "ModelUsageRepository",
    "ModelUsageTotals",
    "decode_conversation_cursor",
    "encode_conversation_cursor",
    "new_message_id",
    "new_session_id",
    "new_usage_id",
    "normalize_conversation_title",
    "turns_from_messages",
]
