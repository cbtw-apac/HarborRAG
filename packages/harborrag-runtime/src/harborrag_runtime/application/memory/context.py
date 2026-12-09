"""The fixed three-exchange context of a public chat turn."""

from __future__ import annotations

import logging
from dataclasses import replace

from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_core.ports.conversation import ConversationHistoryRepository
from harborrag_runtime.memory import MemoryContext
from harborrag_runtime.memory.messages import answer_withheld

RECENT_EXCHANGES = 3
"""Completed exchanges of the session a turn replays to the model."""
logger = logging.getLogger("harborrag.runtime.application.memory.context")


async def recent_memory_context(
    repository: ConversationHistoryRepository,
    identity: MemoryIdentity,
    question: str,
    *,
    reader_fingerprint: str,
) -> MemoryContext:
    """Replay the latest three completed exchanges and preserve the raw query.

    Earlier messages remain stored for conversation browsing. Partial answers,
    unmatched questions, and tool messages are excluded from model context, and so is
    every answer made under another scope fingerprint than ``reader_fingerprint``, or
    stored before access control; the questions of those exchanges stay. This policy
    needs no summarization, query rewrite, or long-term recall.

    Args:
        repository: The conversation store.
        identity: The turn's owner and session.
        question: The question being answered, searched for unchanged.
        reader_fingerprint: ``caller_scope_fingerprint`` of the caller asking now.

    Returns:
        The replayed window, oldest first, and the query to search. A history that cannot
        be read gives an empty window.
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
    replayed = tuple(
        message for message in messages if not answer_withheld(message, reader_fingerprint)
    )
    return replace(context, messages=replayed)


def empty_memory_context(question: str) -> MemoryContext:
    """Return the no-history context a failed memory lookup degrades to."""
    return MemoryContext(messages=(), standalone_query=question)
