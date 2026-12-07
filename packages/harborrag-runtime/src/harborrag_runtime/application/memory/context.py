"""The fixed three-exchange context of a public chat turn."""

from __future__ import annotations

import logging
from dataclasses import replace

from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_core.ports.conversation import ConversationHistoryRepository
from harborrag_runtime.memory import MemoryContext

RECENT_EXCHANGES = 3
logger = logging.getLogger("harborrag.runtime.application.memory.context")


async def recent_memory_context(
    repository: ConversationHistoryRepository,
    identity: MemoryIdentity,
    question: str,
) -> MemoryContext:
    """Replay the latest three completed exchanges and preserve the raw query.

    Earlier messages remain stored for conversation browsing. Partial answers,
    unmatched questions, and tool messages are excluded from model context.
    This policy needs no summarization, query rewrite, or long-term recall.
    """
    context = empty_memory_context(question)
    try:
        messages = await repository.recent_complete_messages(
            identity.conversation(), limit=RECENT_EXCHANGES
        )
    except Exception as error:  # noqa: BLE001 - history availability must not fail a completion
        log_failure(
            logger,
            "memory.context_unavailable",
            error,
            FailureKind.EXPECTED,
            tenant_id=identity.tenant_id,
            user_id=identity.user_id,
            session_id=identity.session_id,
        )
        return context
    return replace(context, messages=messages)


def empty_memory_context(question: str) -> MemoryContext:
    """Return the no-history context a failed memory lookup degrades to."""
    return MemoryContext(messages=(), standalone_query=question)
