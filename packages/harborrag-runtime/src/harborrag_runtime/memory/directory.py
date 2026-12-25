"""Listing, reading, renaming, and deleting the conversations one human owns.

Every operation here is keyed by the authenticated caller's own
``MemoryAccess``: the transport builds it from verified claims, never from
request fields, so "my conversations" is enforced by the storage predicate
rather than by a route remembering to filter. ``user_id`` is what owns a
conversation, so one service credential fronting several people cannot pool
their histories into a single listing.

Deletion is deliberately not implemented here. Erasing a conversation must
also remove the memories and vector points that conversation produced, and
``MemoryAdministrationService.erase_session`` already does exactly that, so
this service delegates to it instead of growing a second erasure path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_core.contracts.errors import HarborNotFoundError, HarborValidationError
from harborrag_core.ports.conversation import (
    ConversationIdentity,
    decode_conversation_cursor,
    encode_conversation_cursor,
    normalize_conversation_title,
)
from harborrag_core.security.access_rules import NOT_FOUND_MESSAGE

from .presenters import conversation_message_data, conversation_summary_data

if TYPE_CHECKING:
    from harborrag_core.ports.conversation import ConversationHistoryRepository
    from harborrag_runtime.memory.access import MemoryAccess
    from harborrag_runtime.memory.administration import MemoryAdministrationService
    from harborrag_runtime.memory.messages import AnswerReader


class ConversationDirectoryService:
    """The caller's own conversation directory: list, read, rename, delete.

    Args:
        repository: Conversation store the directory reads and renames through.
        administration: Memory administration service that owns the erasure path.
    """

    def __init__(
        self,
        repository: ConversationHistoryRepository,
        administration: MemoryAdministrationService,
    ) -> None:
        self._repository = repository
        self._administration = administration

    async def list_conversations(
        self,
        access: MemoryAccess,
        *,
        cursor: str | None = None,
        limit: int = 20,
        title_query: str | None = None,
    ) -> dict[str, object]:
        """Return one page of the caller's sessions, newest activity first.

        Args:
            access: The caller's own conversation key.
            cursor: ``next_cursor`` of the previous page.
            limit: Page size.
            title_query: Keep titles that contain this text, ignoring case.

        Returns:
            ``items`` of sessions and ``next_cursor``, ``None`` on the last page.

        Raises:
            HarborValidationError: The cursor is malformed or not the caller's.
        """
        try:
            page = await self._repository.list_conversations(
                tenant_id=access.tenant_id,
                user_id=access.user_id,
                cursor=cursor,
                limit=limit,
                title_query=(title_query or "").strip() or None,
            )
        except ValueError as exc:
            raise HarborValidationError(str(exc), {"field": "cursor"}) from exc
        return {
            "items": [conversation_summary_data(row) for row in page.conversations],
            "next_cursor": page.next_cursor,
        }

    async def messages(
        self,
        access: MemoryAccess,
        *,
        cursor: str | None = None,
        limit: int = 20,
        reader: AnswerReader,
    ) -> dict[str, object]:
        """Return one page of a session's history, newest first.

        One extra message is read so the last page never advertises a cursor
        that would only lead to an empty page. An answer ``reader`` may not see now is
        redacted, after one document lookup for the whole page.

        Args:
            access: The caller's own conversation key, with its session.
            cursor: ``next_cursor`` of the previous page.
            limit: Page size.
            reader: The caller as a reader of stored answers.

        Returns:
            ``items`` of messages and ``next_cursor``, ``None`` on the last page.

        Raises:
            HarborNotFoundError: The session does not exist or is not the caller's.
            HarborValidationError: The cursor is malformed or not from this session.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        identity = self._identity(access)
        if not await self._repository.exists(identity):
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        try:
            before = None if cursor is None else decode_conversation_cursor(cursor)
            found = await self._repository.history_page(
                identity, before_message_id=before, limit=limit + 1
            )
        except ValueError as exc:
            raise HarborValidationError(str(exc), {"field": "cursor"}) from exc
        page = found[:limit]
        has_more = len(found) > limit
        withheld = await reader.withheld([item for item in page if item.role == "assistant"])
        return {
            "items": [
                conversation_message_data(
                    message, session_id=identity.session_id, redacted=message in withheld
                )
                for message in page
            ],
            "next_cursor": encode_conversation_cursor(page[-1].message_id) if has_more else None,
        }

    async def rename(self, access: MemoryAccess, *, title: str) -> dict[str, object]:
        """Retitle the caller's conversation; blank clears the title."""
        renamed = await self._repository.rename_conversation(
            self._identity(access),
            title=title,
        )
        if not renamed:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        return {
            "session_id": access.session_id,
            "title": normalize_conversation_title(title),
        }

    async def delete(self, access: MemoryAccess) -> dict[str, object]:
        """Erase the conversation, its memories, and their vector points."""
        report = await self._administration.erase_session(
            access.owner(),
            actor=access.principal_id,
        )
        return {"session_id": access.session_id, **report.as_dict()}

    @staticmethod
    def _identity(access: MemoryAccess) -> ConversationIdentity:
        """Return the conversation isolation key; a missing session is a 404, not a 500."""
        if access.session_id is None:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        return ConversationIdentity(
            access.tenant_id,
            access.principal_id,
            access.session_id,
            access.user_id,
        )
