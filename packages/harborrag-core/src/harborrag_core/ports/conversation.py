"""Conversation-memory port shared by chat and persistence adapters.

Two views of the same history coexist here. ``ConversationMessage`` is the
canonical per-message record (user, assistant and system messages with their
citation payloads); ``ConversationTurn`` is the completed user/assistant pair
that chat prompt builders consume. Adapters persist messages only and
derive turns from them with ``turns_from_messages`` so both views can never
disagree.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol
from uuid import uuid4

from harborrag_core.domain.validation import require_identity_fields
from harborrag_core.ports.completion_requests import CompletionRequestStore

ConversationRole = Literal["user", "assistant", "system"]
"""Who authored one persisted conversation message."""

MAX_CONVERSATION_TITLE_LENGTH = 200
"""Longest stored conversation title; longer titles are truncated, not rejected."""

MAX_CONVERSATION_PAGE_LIMIT = 100
"""Largest page a conversation listing will return, whatever the caller asks for."""


def normalize_conversation_title(title: str | None) -> str | None:
    """Trim a caller-supplied title and bound it; blank becomes ``None``."""
    if title is None:
        return None
    trimmed = title.strip()
    if not trimmed:
        return None
    return trimmed[:MAX_CONVERSATION_TITLE_LENGTH]


CONVERSATION_CURSOR_ERROR = "unknown conversation cursor"
"""Message every conversation-listing cursor rejection carries."""


def encode_conversation_cursor(session_id: str) -> str:
    """Encode a session id as the opaque cursor of a conversation listing."""
    return base64.urlsafe_b64encode(session_id.encode()).decode().rstrip("=")


def decode_conversation_cursor(cursor: str) -> str:
    """Decode a listing cursor; malformed input raises ``ValueError``.

    Every implementation shares this codec so an unknown or tampered cursor
    fails the same way it does for the ``messages_after`` message-id cursor,
    rather than silently paging from the start of the listing.
    """
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode()).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(CONVERSATION_CURSOR_ERROR) from exc
    if not decoded.strip():
        raise ValueError(CONVERSATION_CURSOR_ERROR)
    return decoded


def new_session_id() -> str:
    """Generate one API-safe opaque conversation session identifier."""
    return f"ses_{uuid4().hex}"


def new_message_id() -> str:
    """Generate one API-safe opaque conversation message identifier."""
    return f"msg_{uuid4().hex}"


@dataclass(frozen=True, slots=True)
class ConversationIdentity:
    """Isolation key for one authenticated conversation session.

    ``user_id`` is the human who owns the conversation and is load-bearing
    for every predicate; ``principal_id`` is only the credential that acted,
    kept for audit and provenance. One service principal fronting several
    people must not make ``session_id`` the sole separator.
    """

    tenant_id: str
    principal_id: str = field(compare=False)
    session_id: str
    user_id: str

    def __post_init__(self) -> None:
        """Refuse an empty tenant, session or user.

        An empty key is an upstream bug that would pool every such caller into one
        shared ``""`` bucket, which ``MemoryOwner`` refuses too. ``principal_id`` may
        be blank: it is audit provenance, left out of comparison, and a caller that
        builds an identity only as a lookup key leaves it empty.
        """
        require_identity_fields(
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            user_id=self.user_id,
        )


@dataclass(frozen=True, slots=True)
class ConversationTurn:
    """One completed user/assistant exchange persisted as conversation memory."""

    user_content: str
    assistant_content: str
    access_fingerprint: str | None = None
    """The answer's ``ConversationMessage.access_fingerprint``; ``None`` before access control."""
    citations_json: str | None = None
    """The answer's ``ConversationMessage.citations_json``."""


@dataclass(frozen=True, slots=True)
class ConversationMessage:
    """One persisted message of a conversation, in the order it was appended.

    ``message_id`` is caller-generated (see ``new_message_id``) so a caller can
    reference the message it just wrote -- as a paging cursor for
    ``messages_after`` or as memory provenance -- without a read-back.
    """

    message_id: str
    role: ConversationRole
    content: str
    created_at: datetime
    token_count: int | None = None
    citations_json: str | None = None
    """The assistant answer's citations, a JSON list that is empty when it cites nothing.

    A reader who cannot read one of the cited documents now gets the answer redacted.
    ``None`` on user messages. An answer without the list cannot be checked, so it always
    reads redacted.
    """
    partial: bool = False
    """True when the stored text is only what a stream delivered before it ended.

    A deadline, a provider error, or a client disconnect can end a turn after
    some text has reached the user. That text is persisted rather than lost,
    but a reader must be able to tell it apart from a finished answer, so the
    flag is part of the canonical record and not a transport detail.
    """
    mode: str | None = None
    """The chat mode that wrote an assistant answer; ``None`` on user messages."""
    trace_id: str | None = None
    """The trace of the completion that wrote an assistant answer."""
    feedback: str | None = None
    """The reader's ``up`` or ``down`` on an assistant answer; ``None`` until given."""
    access_fingerprint: str | None = None
    """``AccessScope.fingerprint()`` of the tenant scope an assistant answer was made under.

    A reader whose scope has another fingerprint now gets the answer redacted. ``None``
    on user messages and on answers stored before access control, which always read
    redacted.
    """

    def __post_init__(self) -> None:
        """Refuse an empty ID, a naive ``created_at`` or a negative token count."""
        if not self.message_id.strip():
            raise ValueError("conversation message id must be non-empty")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("conversation message created_at must be timezone-aware")
        if self.token_count is not None and self.token_count < 0:
            raise ValueError("conversation message token_count must not be negative")


def turns_from_messages(messages: Iterable[ConversationMessage]) -> tuple[ConversationTurn, ...]:
    """Derive completed user/assistant turns from oldest-first messages.

    A turn is a user message followed by the next completed assistant reply.
    Partial and blank answers are skipped, as are system messages; a user
    message with no completed assistant reply yet (or displaced by a later
    user message) does not form a turn, and an assistant message without a
    preceding user message is ignored. Each turn keeps its answer's access fingerprint and
    citations.
    """
    turns: list[ConversationTurn] = []
    pending_user: str | None = None
    for message in messages:
        if message.role == "user":
            pending_user = (
                message.content if message.content.strip() and not message.partial else None
            )
        elif pending_user is not None and is_complete_reply(message):
            turns.append(
                ConversationTurn(
                    pending_user,
                    message.content,
                    message.access_fingerprint,
                    message.citations_json,
                )
            )
            pending_user = None
    return tuple(turns)


def complete_message_pairs(
    messages: Iterable[ConversationMessage], *, limit: int = 3
) -> tuple[ConversationMessage, ...]:
    """Return the newest complete user/assistant pairs, retaining message metadata.

    Partial and blank answers are not completed replies.
    A later user message displaces an unanswered question. The returned pairs
    are oldest-first so they can be inserted directly into a model prompt.
    """
    if limit < 1:
        raise ValueError("conversation memory limit must be positive")
    pairs: list[tuple[ConversationMessage, ConversationMessage]] = []
    pending: ConversationMessage | None = None
    for message in messages:
        if message.role == "user":
            pending = message if message.content.strip() and not message.partial else None
        elif pending is not None and is_complete_reply(message):
            pairs.append((pending, message))
            pending = None
    return tuple(message for pair in pairs[-limit:] for message in pair)


def is_complete_reply(message: ConversationMessage) -> bool:
    """Whether a message is a completed assistant answer suitable for history."""
    return bool(message.role == "assistant" and not message.partial and message.content.strip())


class ConversationMemory(Protocol):
    """Persistence-neutral completed-turn memory contract."""

    async def recent(
        self,
        identity: ConversationIdentity,
        *,
        limit: int = 2,
    ) -> tuple[ConversationTurn, ...]:
        """Return the newest ``limit`` completed turns, oldest first."""
        ...

    async def append(
        self,
        identity: ConversationIdentity,
        turn: ConversationTurn,
    ) -> None:
        """Store one completed turn as a question and its answer."""
        ...

    async def clear(self, identity: ConversationIdentity) -> None:
        """Remove every message of the session, keeping the session."""
        ...


class ConversationMessageStore(Protocol):
    """Persistence-neutral per-message history contract."""

    async def append_messages(
        self,
        identity: ConversationIdentity,
        messages: Sequence[ConversationMessage],
    ) -> None:
        """Persist ``messages`` after every existing message, in the given order."""
        ...

    async def recent_messages(
        self,
        identity: ConversationIdentity,
        *,
        limit: int,
    ) -> tuple[ConversationMessage, ...]:
        """Return the last ``limit`` messages, oldest-first."""
        ...

    async def recent_complete_messages(
        self, identity: ConversationIdentity, *, limit: int = 3
    ) -> tuple[ConversationMessage, ...]:
        """Return at most ``limit`` complete pairs, omitting partial/unanswered turns."""
        ...

    async def messages_after(
        self,
        identity: ConversationIdentity,
        *,
        after_message_id: str | None,
        limit: int,
    ) -> tuple[ConversationMessage, ...]:
        """Return up to ``limit`` messages strictly after ``after_message_id``, oldest-first.

        ``None`` pages from the start of the history. An ``after_message_id``
        that does not belong to ``identity`` raises ``ValueError`` so a stale
        cursor is never silently mistaken for the start of the history.
        """
        ...

    async def history_page(
        self,
        identity: ConversationIdentity,
        *,
        before_message_id: str | None,
        limit: int,
    ) -> tuple[ConversationMessage, ...]:
        """Return up to ``limit`` history messages older than ``before_message_id``, newest first.

        History holds user messages and assistant answers that are not
        ``partial``; system messages and cut-short answers are left out.
        ``None`` pages from the newest message. A ``before_message_id`` that
        is not a history message of ``identity`` raises ``ValueError``.
        """
        ...

    async def clear_messages(self, identity: ConversationIdentity) -> None:
        """Remove every message of the session, keeping the session."""
        ...


class ConversationSessions(Protocol):
    """Lifecycle contract for persisted conversation session resources."""

    async def create(
        self,
        identity: ConversationIdentity,
        *,
        title: str | None = None,
        project_id: str | None = None,
    ) -> None:
        """Create the session; ``project_id`` scopes it for its whole life."""
        ...

    async def exists(self, identity: ConversationIdentity) -> bool:
        """Report whether the session exists."""
        ...

    async def delete(self, identity: ConversationIdentity) -> bool:
        """Remove the session itself, reporting whether it was the caller's.

        Clearing a session's messages is not the same as deleting it: an
        emptied session still exists, so it keeps appearing in the caller's
        conversation list. Erasure needs this to actually remove the row.
        """
        ...

    async def erase_completions(self, *, tenant_id: str, user_id: str) -> int:
        """Delete every stored completion request of one end user, returning how many.

        Requests with and without a session go, stored answers included, so a key
        the user sent before can be claimed again.
        """
        ...


@dataclass(frozen=True, slots=True)
class ConversationSummaryRow:
    """One row of a conversation listing, without any message content.

    ``message_count`` counts the messages ``history_page`` returns.
    """

    session_id: str
    title: str | None
    created_at: datetime
    updated_at: datetime
    message_count: int
    project_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConversationPage:
    """One page of a user's conversations, newest-activity first."""

    conversations: tuple[ConversationSummaryRow, ...]
    next_cursor: str | None


class ConversationDirectory(Protocol):
    """Listing and renaming of the conversations one human owns."""

    async def list_conversations(  # noqa: PLR0913 - one listing filter per argument
        self,
        *,
        tenant_id: str,
        user_id: str,
        cursor: str | None = None,
        limit: int = 20,
        title_query: str | None = None,
    ) -> ConversationPage:
        """Return the user's conversations newest-activity first.

        ``limit`` is clamped to 1..``MAX_CONVERSATION_PAGE_LIMIT``. ``cursor``
        is opaque and only valid for this ordering; an unknown or malformed
        cursor raises ``ValueError`` rather than silently paging from the start.
        ``title_query`` keeps titles that contain it, ignoring case, matched
        literally.
        """
        ...

    async def get_conversation(
        self, identity: ConversationIdentity
    ) -> ConversationSummaryRow | None:
        """Read one of the caller's conversations, or ``None`` when it is not theirs."""
        ...

    async def rename_conversation(
        self,
        identity: ConversationIdentity,
        *,
        title: str,
    ) -> bool:
        """Retitle the conversation; ``False`` when it is not the caller's."""
        ...

    async def set_generated_title(self, identity: ConversationIdentity, *, title: str) -> bool:
        """Set the first generated title unless any title was already assigned.

        A manual rename, including clearing the title, permanently wins over
        automatic generation. Return whether this call assigned the title.
        """
        ...

    async def get_title(self, identity: ConversationIdentity) -> str | None:
        """Read the caller's conversation title, or none for an unknown session."""
        ...


class ConversationTurnLeases(Protocol):
    """Shared renewable ownership of a conversation's active completion."""

    async def acquire_turn_lease(
        self, identity: ConversationIdentity, *, token: str, lease_seconds: float
    ) -> bool:
        """Claim an existing owned session whose previous lease has expired."""
        ...

    async def renew_turn_lease(
        self, identity: ConversationIdentity, *, token: str, lease_seconds: float
    ) -> bool:
        """Extend a live matching lease; return false after ownership is lost."""
        ...

    async def release_turn_lease(self, identity: ConversationIdentity, *, token: str) -> None:
        """Release only the caller's lease, leaving a successor untouched."""
        ...


class ConversationRepository(
    ConversationMemory,
    ConversationSessions,
    ConversationTurnLeases,
    CompletionRequestStore,
    Protocol,
):
    """Combined session lifecycle and completed-turn persistence contract."""


class ConversationHistoryRepository(
    ConversationRepository,
    ConversationMessageStore,
    ConversationDirectory,
    Protocol,
):
    """Session lifecycle, both history views, and the conversation directory."""
