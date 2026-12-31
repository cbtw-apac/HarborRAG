"""Bounded process-local conversation history for unit tests and local checks."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborConflictError
from harborrag_core.ports.completion_requests import (
    KEY_RETENTION_SECONDS,
    STALE_CLAIM_SECONDS,
    CompletionClaim,
)
from harborrag_core.ports.conversation import (
    CONVERSATION_CURSOR_ERROR,
    MAX_CONVERSATION_PAGE_LIMIT,
    ConversationIdentity,
    ConversationMessage,
    ConversationPage,
    ConversationSummaryRow,
    ConversationTurn,
    complete_message_pairs,
    decode_conversation_cursor,
    encode_conversation_cursor,
    is_complete_reply,
    new_message_id,
    normalize_conversation_title,
    turns_from_messages,
)
from harborrag_core.ports.conversation_leases import ConversationLeaseContext


def _require_positive(limit: int) -> None:
    if limit < 1:
        raise ValueError("conversation memory limit must be positive")


def _in_history(message: ConversationMessage) -> bool:
    return message.role == "user" or is_complete_reply(message)


def _title_contains(title: str | None, query: str | None) -> bool:
    return not query or (title is not None and query.casefold() in title.casefold())


@dataclass(slots=True)
class _SessionState:
    """Session metadata the message list itself cannot carry."""

    created_at: datetime
    updated_at: datetime
    title: str | None = None
    title_source: str | None = None
    project_id: str | None = None
    lease_token: str | None = None
    lease_expires_at: datetime | None = None


class InMemoryConversationMemory:
    """Implements ``ConversationHistoryRepository`` over per-session message lists.

    Sessions are evicted least-recently-used past ``max_sessions``; each
    session keeps its newest ``max_messages`` messages (default
    ``2 * max_turns``, i.e. ``max_turns`` complete user/assistant pairs).
    """

    def __init__(
        self,
        *,
        max_sessions: int = 10_000,
        max_turns: int = 20,
        max_messages: int | None = None,
    ) -> None:
        if max_sessions < 1 or max_turns < 1 or (max_messages is not None and max_messages < 1):
            raise ValueError("conversation memory bounds must be positive")
        self._max_sessions = max_sessions
        self._max_messages = max_messages if max_messages is not None else max_turns * 2
        self._sessions: OrderedDict[
            ConversationIdentity,
            tuple[ConversationMessage, ...],
        ] = OrderedDict()
        self._state: dict[ConversationIdentity, _SessionState] = {}
        self._lock = asyncio.Lock()
        self._completion_claims: dict[tuple[str, str, str], tuple[str, CompletionClaim]] = {}
        self._completion_claimed_at: dict[tuple[str, str, str], datetime] = {}
        self._completion_sessions: dict[tuple[str, str, str], str] = {}
        self._lease_context = ConversationLeaseContext()

    async def claim_completion(
        self, *, tenant_id: str, user_id: str, key: str, request_hash: str
    ) -> CompletionClaim:
        """Claim a completion key, mirroring ``SqlCompletionRequestStore``.

        An abandoned claim must not wedge its key, and nothing else ends ``in_progress``;
        past retention the key starts over.
        """
        identity = (tenant_id, user_id, key)
        async with self._lock:
            existing = self._completion_claims.get(identity)
            if existing is not None:
                stored_hash, claim = existing
                claimed_at = self._completion_claimed_at.get(identity)
                age = utc_now() - claimed_at if claimed_at is not None else None
                abandoned = age is None or age >= timedelta(seconds=STALE_CLAIM_SECONDS)
                expired = age is None or age >= timedelta(seconds=KEY_RETENTION_SECONDS)
                if not (expired and (claim.status != "in_progress" or abandoned)):
                    if stored_hash != request_hash:
                        return CompletionClaim("conflict")
                    if claim.status != "in_progress" or not abandoned:
                        return claim
            self._completion_claims[identity] = (request_hash, CompletionClaim("in_progress"))
            self._completion_claimed_at[identity] = utc_now()
            return CompletionClaim("claimed")

    async def finish_completion(  # noqa: PLR0913 - mirrors the scoped idempotency port
        self,
        *,
        tenant_id: str,
        user_id: str,
        key: str,
        request_hash: str,
        response_json: str | None,
        session_id: str | None = None,
    ) -> None:
        """Record the response for a claim held by this request hash; ignore any other."""
        identity = (tenant_id, user_id, key)
        async with self._lock:
            existing = self._completion_claims.get(identity)
            if (
                existing is None
                or existing[0] != request_hash
                or existing[1].status != "in_progress"
            ):
                return
            if session_id is not None:
                self._completion_sessions[identity] = session_id
                if ConversationIdentity(tenant_id, "", session_id, user_id) not in self._sessions:
                    response_json = None
            self._completion_claims[identity] = (
                request_hash,
                CompletionClaim(
                    "completed" if response_json is not None else "failed", response_json
                ),
            )

    async def release_completion(
        self, *, tenant_id: str, user_id: str, key: str, request_hash: str
    ) -> None:
        """Release a claim held by this request hash so the key can be retried."""
        identity = (tenant_id, user_id, key)
        async with self._lock:
            existing = self._completion_claims.get(identity)
            if (
                existing is None
                or existing[0] != request_hash
                or existing[1].status != "in_progress"
            ):
                return
            del self._completion_claims[identity]
            self._completion_claimed_at.pop(identity, None)
            self._completion_sessions.pop(identity, None)

    async def erase_completions(self, *, tenant_id: str, user_id: str) -> int:
        """Drop every completion claim of one end user, with or without a session."""
        async with self._lock:
            owned = [key for key in self._completion_claims if key[:2] == (tenant_id, user_id)]
            for key in owned:
                del self._completion_claims[key]
                self._completion_claimed_at.pop(key, None)
                self._completion_sessions.pop(key, None)
            return len(owned)

    async def create(
        self,
        identity: ConversationIdentity,
        *,
        title: str | None = None,
        project_id: str | None = None,
    ) -> None:
        """Create the session if absent, evicting the least recently used past the bound."""
        now = utc_now()
        async with self._lock:
            self._sessions.setdefault(identity, ())
            self._state.setdefault(
                identity,
                _SessionState(
                    created_at=now,
                    updated_at=now,
                    title=normalize_conversation_title(title),
                    title_source="manual" if normalize_conversation_title(title) else None,
                    project_id=project_id,
                ),
            )
            self._sessions.move_to_end(identity)
            self._evict()

    async def exists(self, identity: ConversationIdentity) -> bool:
        """Return whether the session is stored."""
        async with self._lock:
            return identity in self._sessions

    async def delete(self, identity: ConversationIdentity) -> bool:
        """Drop the caller's own session and its messages together."""
        async with self._lock:
            self._require_write_access(identity)
            existed = self._sessions.pop(identity, None) is not None
            self._state.pop(identity, None)
            for key, session_id in self._completion_sessions.items():
                if (
                    key[:2] == (identity.tenant_id, identity.user_id)
                    and session_id == identity.session_id
                ):
                    request_hash, _ = self._completion_claims[key]
                    self._completion_claims[key] = (request_hash, CompletionClaim("failed"))
            return existed

    def _evict(self) -> None:
        while len(self._sessions) > self._max_sessions:
            evicted, _ = self._sessions.popitem(last=False)
            self._state.pop(evicted, None)

    def _summary(
        self, identity: ConversationIdentity, state: _SessionState
    ) -> ConversationSummaryRow:
        return ConversationSummaryRow(
            session_id=identity.session_id,
            title=state.title,
            created_at=state.created_at,
            updated_at=state.updated_at,
            message_count=sum(map(_in_history, self._sessions.get(identity, ()))),
            project_id=state.project_id,
        )

    def _summaries(self, tenant_id: str, user_id: str) -> list[ConversationSummaryRow]:
        rows = [
            self._summary(identity, state)
            for identity, state in self._state.items()
            if identity.tenant_id == tenant_id and identity.user_id == user_id
        ]
        rows.sort(key=lambda row: (row.updated_at, row.session_id), reverse=True)
        return rows

    async def list_conversations(  # noqa: PLR0913 - mirrors the directory port
        self,
        *,
        tenant_id: str,
        user_id: str,
        cursor: str | None = None,
        limit: int = 20,
        title_query: str | None = None,
    ) -> ConversationPage:
        """Page the identity's own conversations, newest activity first."""
        size = max(1, min(limit, MAX_CONVERSATION_PAGE_LIMIT))
        async with self._lock:
            rows = self._summaries(tenant_id, user_id)
        if cursor is not None:
            anchor = decode_conversation_cursor(cursor)
            positions = [i for i, row in enumerate(rows) if row.session_id == anchor]
            if not positions:
                raise ValueError(CONVERSATION_CURSOR_ERROR)
            rows = rows[positions[0] + 1 :]
        rows = [row for row in rows if _title_contains(row.title, title_query)]
        page = tuple(rows[:size])
        has_more = len(rows) > size and bool(page)
        next_cursor = encode_conversation_cursor(page[-1].session_id) if has_more else None
        return ConversationPage(conversations=page, next_cursor=next_cursor)

    async def get_conversation(
        self, identity: ConversationIdentity
    ) -> ConversationSummaryRow | None:
        """Return the identity's conversation summary, or None when absent."""
        async with self._lock:
            state = self._state.get(identity)
            return None if state is None else self._summary(identity, state)

    async def rename_conversation(
        self,
        identity: ConversationIdentity,
        *,
        title: str,
    ) -> bool:
        """Set a manual title; return False when the session is absent."""
        async with self._lock:
            state = self._state.get(identity)
            if state is None:
                return False
            state.title = normalize_conversation_title(title)
            state.title_source = "manual"
            return True

    async def set_generated_title(self, identity: ConversationIdentity, *, title: str) -> bool:
        """Set a generated title unless one was set manually; return whether it was stored."""
        normalized = normalize_conversation_title(title)
        async with self._lock:
            self._require_write_access(identity)
            state = self._state.get(identity)
            if state is None or state.title_source is not None or normalized is None:
                return False
            state.title = normalized
            state.title_source = "generated"
            return True

    async def get_title(self, identity: ConversationIdentity) -> str | None:
        """Return the stored title, or None when absent or unset."""
        async with self._lock:
            state = self._state.get(identity)
            return state.title if state else None

    async def acquire_turn_lease(
        self, identity: ConversationIdentity, *, token: str, lease_seconds: float
    ) -> bool:
        """Take the session's turn lease, or return False while another holder has it."""
        async with self._lock:
            state = self._state.get(identity)
            now = utc_now()
            if state is None or (
                state.lease_token is not None
                and state.lease_expires_at is not None
                and state.lease_expires_at > now
            ):
                return False
            state.lease_token = token
            state.lease_expires_at = now + timedelta(seconds=lease_seconds)
            self._lease_context.bind(identity, token)
            return True

    async def renew_turn_lease(
        self, identity: ConversationIdentity, *, token: str, lease_seconds: float
    ) -> bool:
        """Extend the lease for the holder of ``token``; return whether it was still held."""
        async with self._lock:
            state = self._state.get(identity)
            now = utc_now()
            if (
                state is None
                or state.lease_token != token
                or state.lease_expires_at is None
                or state.lease_expires_at <= now
            ):
                return False
            state.lease_expires_at = now + timedelta(seconds=lease_seconds)
            return True

    async def release_turn_lease(self, identity: ConversationIdentity, *, token: str) -> None:
        """Release the lease if ``token`` still holds it."""
        async with self._lock:
            state = self._state.get(identity)
            if state is not None and state.lease_token == token:
                state.lease_token = None
                state.lease_expires_at = None
            self._lease_context.release(identity, token)

    def _require_write_access(self, identity: ConversationIdentity) -> None:
        state = self._state.get(identity)
        if state is None:
            return
        token = self._lease_context.token(identity)
        active = state.lease_expires_at is not None and state.lease_expires_at > utc_now()
        if (token is not None and (not active or token != state.lease_token)) or (
            token is None and state.lease_token is not None and active
        ):
            raise HarborConflictError("conversation has an active completion or its lease was lost")

    def _touch(self, identity: ConversationIdentity) -> tuple[ConversationMessage, ...]:
        messages = self._sessions.get(identity, ())
        if messages:
            self._sessions.move_to_end(identity)
        return messages

    async def append_messages(
        self,
        identity: ConversationIdentity,
        messages: Sequence[ConversationMessage],
    ) -> None:
        """Append messages to the session, keeping the newest ``max_messages``."""
        async with self._lock:
            self._require_write_access(identity)
            if identity not in self._sessions:
                raise ValueError("conversation session does not exist")
            existing = self._sessions[identity]
            self._sessions[identity] = (*existing, *messages)[-self._max_messages :]
            state = self._state.get(identity)
            if state is not None:
                state.updated_at = utc_now()
            self._sessions.move_to_end(identity)
            self._evict()

    async def recent_messages(
        self,
        identity: ConversationIdentity,
        *,
        limit: int,
    ) -> tuple[ConversationMessage, ...]:
        """Return the newest ``limit`` messages, oldest first."""
        _require_positive(limit)
        async with self._lock:
            return self._touch(identity)[-limit:]

    async def messages_after(
        self,
        identity: ConversationIdentity,
        *,
        after_message_id: str | None,
        limit: int,
    ) -> tuple[ConversationMessage, ...]:
        """Return messages after ``after_message_id`` (from the start when None), oldest first.

        Args:
            identity: The session's owner and ID.
            after_message_id: The cursor message, or ``None`` for the start.
            limit: Most messages to return; at least 1.

        Returns:
            Up to ``limit`` messages after the cursor, oldest first.

        Raises:
            ValueError: ``after_message_id`` is not in the session.
        """
        _require_positive(limit)
        async with self._lock:
            messages = self._touch(identity)
        if after_message_id is None:
            return messages[:limit]
        for index, message in enumerate(messages):
            if message.message_id == after_message_id:
                return messages[index + 1 : index + 1 + limit]
        raise ValueError("unknown conversation message cursor")

    async def history_page(
        self,
        identity: ConversationIdentity,
        *,
        before_message_id: str | None,
        limit: int,
    ) -> tuple[ConversationMessage, ...]:
        """Return messages older than ``before_message_id`` (the newest when None), newest first.

        Args:
            identity: The session's owner and ID.
            before_message_id: The cursor message, or ``None`` for the newest.
            limit: Most messages to return; at least 1.

        Returns:
            Up to ``limit`` history messages before the cursor, newest first.

        Raises:
            ValueError: ``before_message_id`` is not in the history.
        """
        _require_positive(limit)
        async with self._lock:
            history = tuple(reversed([m for m in self._touch(identity) if _in_history(m)]))
        if before_message_id is None:
            return history[:limit]
        for index, message in enumerate(history):
            if message.message_id == before_message_id:
                return history[index + 1 : index + 1 + limit]
        raise ValueError("unknown conversation message cursor")

    async def clear_messages(self, identity: ConversationIdentity) -> None:
        """Remove every message of the session, keeping the session itself."""
        async with self._lock:
            self._require_write_access(identity)
            if identity in self._sessions:
                self._sessions[identity] = ()

    async def recent_complete_messages(
        self, identity: ConversationIdentity, *, limit: int = 3
    ) -> tuple[ConversationMessage, ...]:
        """Return the newest complete user and assistant pairs, oldest first."""
        _require_positive(limit)
        async with self._lock:
            return complete_message_pairs(self._touch(identity), limit=limit)

    async def recent(
        self,
        identity: ConversationIdentity,
        *,
        limit: int = 2,
    ) -> tuple[ConversationTurn, ...]:
        """Return the newest ``limit`` completed turns, oldest first."""
        _require_positive(limit)
        async with self._lock:
            messages = self._touch(identity)
        return turns_from_messages(messages)[-limit:]

    async def append(
        self,
        identity: ConversationIdentity,
        turn: ConversationTurn,
    ) -> None:
        """Append one completed turn as a user and assistant message pair.

        The answer keeps the turn's access fingerprint and citations.
        """
        now = utc_now()
        await self.append_messages(
            identity,
            (
                ConversationMessage(new_message_id(), "user", turn.user_content, now),
                ConversationMessage(
                    new_message_id(),
                    "assistant",
                    turn.assistant_content,
                    now,
                    citations_json=turn.citations_json,
                    access_fingerprint=turn.access_fingerprint,
                ),
            ),
        )

    async def clear(self, identity: ConversationIdentity) -> None:
        """Remove the session's messages."""
        await self.clear_messages(identity)
