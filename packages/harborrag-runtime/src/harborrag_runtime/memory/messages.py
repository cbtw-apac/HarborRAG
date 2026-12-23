"""Persist one completed conversation turn, and decide who may be shown its answer.

``record_exchange`` stores the question and the answer in one write, with the answer's
mode, trace, numbered citations and the fingerprint of the caller's scope, so the
assistant message ID can serve as the completion's ``completion_id``.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Literal, get_args

from harborrag_core.base import utc_now
from harborrag_core.ports.conversation import (
    ConversationIdentity,
    ConversationMessage,
    ConversationMessageStore,
    new_message_id,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import scope_for
from harborrag_core.security.grants import CallerAccess

ChatMode = Literal["instant", "classic"]
"""The answer modes chat runs in this release."""
CHAT_MODES: tuple[ChatMode, ...] = get_args(ChatMode)


def caller_scope_fingerprint(caller: CallerAccess, tenant_id: str) -> str:
    """Return the fingerprint of everything the caller may read in the tenant.

    A stored answer is shown, and a stored completion replayed, only while the caller's
    scope keeps this fingerprint. It covers the whole tenant scope, not one turn's
    narrowing, so any change to what the caller may read there changes it.

    Args:
        caller: The caller and grants the request's key resolved to.
        tenant_id: The tenant the request acts in.

    Returns:
        ``AccessScope.fingerprint()`` of ``scope_for(caller.grants, tenant_id)``.
    """
    return scope_for(caller.grants, TenantId(tenant_id)).fingerprint()


def made_under_other_access(answer_fingerprint: str | None, reader_fingerprint: str) -> bool:
    """Tell whether an answer stored under ``answer_fingerprint`` must be kept from a reader.

    This is the one rule for the history listing and for every prompt a new turn builds.
    An answer made under another scope fingerprint than the reader's now is kept from
    them, and so is one stored before access control, whose fingerprint is ``None``.

    Args:
        answer_fingerprint: The fingerprint stored with the answer.
        reader_fingerprint: ``caller_scope_fingerprint`` of the reader now.

    Returns:
        True when the answer was made under other access than the reader's.
    """
    return answer_fingerprint != reader_fingerprint


def answer_withheld(message: ConversationMessage, reader_fingerprint: str) -> bool:
    """Tell whether a stored message is an answer made under other access than the reader's.

    A user's own question is never withheld.

    Args:
        message: The stored message.
        reader_fingerprint: ``caller_scope_fingerprint`` of the reader now.

    Returns:
        True when ``message`` is an answer ``made_under_other_access`` says to withhold.
    """
    return message.role == "assistant" and made_under_other_access(
        message.access_fingerprint, reader_fingerprint
    )


@dataclass(frozen=True, slots=True)
class CitationRecord:
    """One numbered source of an assistant answer, stored as history returns it.

    Attributes:
        n: The ``[n]`` marker in the answer, from 1.
        chunk_id: The cited chunk.
        document_id: The document the chunk belongs to.
        title: The document's title.
        snippet: The cited passage, shortened.
        url: Link to the original item, if any.
        page: Page in an attachment, if any.

    Raises:
        ValueError: ``n`` is below 1.
    """

    n: int
    chunk_id: str
    document_id: str
    title: str
    snippet: str
    url: str | None = None
    page: int | None = None

    def __post_init__(self) -> None:
        """Reject a citation number below 1."""
        if self.n < 1:
            raise ValueError("citation n starts at 1")


@dataclass(frozen=True, slots=True)
class ExchangeRecord:
    """One completed question and its answer, with what the answer was built from.

    ``answer_id`` is the assistant message id; a caller that must hand it out
    before the write (a completion's ``completion_id``) generates it with
    ``new_message_id`` and passes it here.

    Attributes:
        question: The user's question.
        answer: The answer as returned, citation markers renumbered.
        mode: The chat mode that answered.
        trace_id: The trace of the completion.
        citations: The cited passages, ``n`` ascending.
        completion_tokens: Tokens the model spent on the answer, if known.
        question_id: Message ID of the question.
        answer_id: Message ID of the answer.
        access_fingerprint: ``caller_scope_fingerprint`` of the caller who asked. ``None``
            stores the answer as one made before access control, which always reads
            redacted.

    Raises:
        ValueError: ``mode`` is not one of ``CHAT_MODES``.
    """

    question: str
    answer: str
    mode: ChatMode
    trace_id: str
    citations: tuple[CitationRecord, ...] = ()
    completion_tokens: int | None = None
    question_id: str = field(default_factory=new_message_id)
    answer_id: str = field(default_factory=new_message_id)
    access_fingerprint: str | None = None

    def __post_init__(self) -> None:
        """Reject a mode outside ``CHAT_MODES``."""
        if self.mode not in CHAT_MODES:
            raise ValueError(f"exchange mode must be one of {', '.join(CHAT_MODES)}")


async def record_exchange(
    store: ConversationMessageStore,
    identity: ConversationIdentity,
    exchange: ExchangeRecord,
) -> tuple[ConversationMessage, ConversationMessage]:
    """Persist a user message and its assistant answer in one write.

    Only the answer carries the exchange's ``access_fingerprint``.

    Args:
        store: The conversation message store.
        identity: The owner and session the exchange belongs to.
        exchange: The question, the answer and the answer's metadata.

    Returns:
        The stored user message and assistant message, in that order.

    Raises:
        ValueError: The session does not exist.
        HarborConflictError: Another completion holds the session's turn lease, or the
            caller's lease expired; a plain conflict, answered as ``invalid_state``.
    """
    created_at = utc_now()
    question = ConversationMessage(
        message_id=exchange.question_id,
        role="user",
        content=exchange.question,
        created_at=created_at,
    )
    answer = ConversationMessage(
        message_id=exchange.answer_id,
        role="assistant",
        content=exchange.answer,
        created_at=created_at,
        token_count=exchange.completion_tokens,
        citations_json=json.dumps([asdict(citation) for citation in exchange.citations]),
        mode=exchange.mode,
        trace_id=exchange.trace_id,
        access_fingerprint=exchange.access_fingerprint,
    )
    await store.append_messages(identity, (question, answer))
    return question, answer
