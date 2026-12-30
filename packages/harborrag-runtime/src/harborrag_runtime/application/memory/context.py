"""The fixed three-exchange context of a public chat turn."""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import replace

from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_core.ports.conversation import ConversationHistoryRepository, ConversationMessage
from harborrag_runtime.memory import MemoryContext
from harborrag_runtime.memory.messages import AnswerReader

RECENT_EXCHANGES = 3
"""Completed exchanges of the session a turn replays to the model."""
logger = logging.getLogger("harborrag.runtime.application.memory.context")


async def recent_memory_context(
    repository: ConversationHistoryRepository,
    identity: MemoryIdentity,
    question: str,
    *,
    reader: AnswerReader,
) -> MemoryContext:
    """Replay the latest three completed exchanges and preserve the raw query.

    Earlier messages remain stored for conversation browsing. Partial answers,
    unmatched questions, and tool messages are excluded from model context, and so is
    every exchange whose answer is withheld from ``reader``. Its question goes too: models
    that need user and assistant turns to alternate refuse a question left alone. This
    policy needs no summarization, query rewrite, or long-term recall.

    Args:
        repository: The conversation store.
        identity: The turn's owner and session.
        question: The question being answered, searched for unchanged.
        reader: The caller asking now, as a reader of stored answers.

    Returns:
        The replayed window, oldest first, and the query to search. A history that cannot
        be read, or checked against the permission store, gives an empty window.
    """
    context = empty_memory_context(question)
    try:
        messages = await repository.recent_complete_messages(
            identity.conversation(), limit=RECENT_EXCHANGES
        )
        withheld = await reader.withheld([item for item in messages if item.role == "assistant"])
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
    return replace(context, messages=_readable_exchanges(messages, withheld))


def _readable_exchanges(
    messages: Sequence[ConversationMessage], withheld: Collection[ConversationMessage]
) -> tuple[ConversationMessage, ...]:
    """Return the exchanges whose answer is not withheld, each with its question."""
    readable: list[ConversationMessage] = []
    exchange: list[ConversationMessage] = []
    for message in messages:
        exchange.append(message)
        if message.role == "assistant":
            if message not in withheld:
                readable.extend(exchange)
            exchange = []
    return tuple(readable)


def empty_memory_context(question: str) -> MemoryContext:
    """Return the no-history context a failed memory lookup degrades to."""
    return MemoryContext(messages=(), standalone_query=question)
