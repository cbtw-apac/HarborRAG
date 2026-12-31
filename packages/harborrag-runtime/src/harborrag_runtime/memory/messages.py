"""Build and persist per-message history records for one conversation turn.

The question and the answer are written separately, because they become
durable at different moments: the question is committed to as soon as the
turn starts, while the answer only exists once the provider has delivered
text. A streamed turn that dies mid-flight therefore still leaves both the
question and whatever answer reached the caller, the latter marked
``partial``.

``record_exchange`` writes a completed exchange in one write instead, with the
answer's mode, trace, numbered citations and the fingerprint of the caller's scope,
so the assistant message id can serve as the completion's ``completion_id``.

``AnswerReader`` decides who may read a stored answer later. Everything that reads stored
answers asks it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import asdict, dataclass, field
from typing import Literal, get_args

from pydantic import BaseModel, TypeAdapter, ValidationError

from harborrag_core.base import utc_now
from harborrag_core.ports.conversation import (
    ConversationIdentity,
    ConversationMessage,
    ConversationMessageStore,
    ConversationTurn,
    new_message_id,
)
from harborrag_core.schemas.ids import DocumentId, TenantId
from harborrag_core.security.access_rules import scope_for
from harborrag_core.security.context import AccessScope
from harborrag_core.security.grants import CallerAccess

logger = logging.getLogger("harborrag.memory.messages")

ChatMode = Literal["instant", "classic"]
"""The answer modes chat runs in this release."""
CHAT_MODES: tuple[ChatMode, ...] = get_args(ChatMode)


type DocumentLookup = Callable[
    [AccessScope, Collection[DocumentId]], Awaitable[frozenset[DocumentId]]
]
"""Returns which of the documents a scope may read now; it reads nothing for no documents."""


class CitedDocument(BaseModel):
    """The part of a stored citation that decides who may read its answer.

    Attributes:
        document_id: The document the answer cites.
    """

    document_id: DocumentId


_CITED_DOCUMENTS = TypeAdapter(list[CitedDocument])


@dataclass(frozen=True, slots=True)
class AnswerReader:
    """A caller who reads stored answers, directly or through a model's prompt.

    Attributes:
        scope: Everything the caller may read in the tenant now, not one turn's narrowing.
        lookup: Returns which documents the scope may read now.
    """

    scope: AccessScope
    lookup: DocumentLookup

    @classmethod
    def for_caller(
        cls, caller: CallerAccess, tenant_id: str, lookup: DocumentLookup
    ) -> AnswerReader:
        """Return the reader who may read what the caller's grants cover in the tenant.

        Args:
            caller: The caller and grants the request's key resolved to.
            tenant_id: The tenant the request acts in.
            lookup: Returns which documents a scope may read now.

        Returns:
            The caller as a reader of stored answers.
        """
        return cls(scope_for(caller.grants, TenantId(tenant_id)), lookup)

    @property
    def fingerprint(self) -> str:
        """The fingerprint of the scope, which an answer to this caller is stored under."""
        return self.scope.fingerprint()

    async def withheld[AnswerT: (ConversationMessage, ConversationTurn)](
        self, answers: Collection[AnswerT]
    ) -> frozenset[AnswerT]:
        """Return the answers that must be kept from this reader.

        This is the one rule for the history listing and for every prompt a new turn builds.
        An answer made under another scope fingerprint than the reader's now is withheld, and
        so is one stored before access control, whose fingerprint is ``None``. The
        fingerprint does not change when a document is removed, so an answer is withheld too
        when it cites a document the reader cannot read now, or when its citations are missing
        or unreadable. The documents of all answers are looked up at once.

        Args:
            answers: Stored answers. A user's own question is never withheld, so leave it out.

        Returns:
            The withheld ones among ``answers``.

        Raises:
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        fingerprint = self.fingerprint
        cited = {
            answer: _cited_documents(answer.citations_json)
            for answer in answers
            if answer.access_fingerprint == fingerprint
        }
        readable = await self.lookup(
            self.scope, {document for documents in cited.values() for document in documents or ()}
        )
        return frozenset(
            answer
            for answer in answers
            if (documents := cited.get(answer)) is None or not documents <= readable
        )


def _cited_documents(citations_json: str | None) -> frozenset[DocumentId] | None:
    """Return the documents an answer cites, or ``None`` when its citations do not tell."""
    try:
        citations = _CITED_DOCUMENTS.validate_json(citations_json or "")
    except ValidationError:
        return None
    return frozenset(citation.document_id for citation in citations)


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
    document_version_id: str | None = None
    document_kind: str | None = None
    section_path: list[str] = field(default_factory=list)
    source_item_id: str | None = None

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
        access_fingerprint: ``AnswerReader.fingerprint`` of the caller who asked. ``None``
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


def question_message(content: str) -> ConversationMessage:
    """The user's question, persisted before the model is called.

    Prompt tokens are not attributable to one message, so this record carries
    no ``token_count``; the answer carries the completion count instead.
    """
    return ConversationMessage(
        message_id=new_message_id(),
        role="user",
        content=content,
        created_at=utc_now(),
    )


def answer_message(
    content: str,
    *,
    citations: Sequence[object] = (),
    completion_tokens: int | None = None,
    partial: bool = False,
) -> ConversationMessage:
    """The assistant answer, with the citations already returned to the caller.

    Both the streaming and the non-streaming path build their answer here, so
    an incomplete stream is marked exactly the same way whichever path wrote
    it. ``partial`` defaults to False: a turn is complete unless a caller says
    otherwise, and it is a field on the canonical record so the flag survives
    a database round trip rather than only living in this process.
    """
    return ConversationMessage(
        message_id=new_message_id(),
        role="assistant",
        content=content,
        created_at=utc_now(),
        token_count=completion_tokens,
        citations_json=json.dumps(list(citations)) if citations else None,
        partial=partial,
    )


async def append_exchange(
    store: ConversationMessageStore,
    identity: ConversationIdentity,
    messages: Sequence[ConversationMessage],
) -> tuple[ConversationMessage, ...] | None:
    """Append ``messages`` and return them; ``None`` (never raise) on failure.

    The model call has already been paid for by the time this runs, so a
    memory failure must not turn a good answer into a 503. It is logged with
    identifiers only -- never prompt or answer text. The persisted records are
    returned so long-term extraction can cite them as provenance without
    re-deriving their identifiers.
    """
    persisted = tuple(messages)
    try:
        await store.append_messages(identity, persisted)
    except Exception:  # noqa: BLE001 - non-fatal by design
        logger.exception(
            "Conversation memory append failed for tenant=%s session=%s; "
            "answer returned without persisting the turn",
            identity.tenant_id,
            identity.session_id,
        )
        return None
    return persisted


async def append_message(
    store: ConversationMessageStore,
    identity: ConversationIdentity,
    message: ConversationMessage,
) -> ConversationMessage | None:
    """Append one message and return it; ``None`` (never raise) on failure."""
    persisted = await append_exchange(store, identity, (message,))
    return None if persisted is None else persisted[0]
