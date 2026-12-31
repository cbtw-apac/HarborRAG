"""Conversation-directory and memory-administration use cases.

Both surfaces answer "what does this deployment remember about me, and make it
stop": the conversation directory reads and retitles the caller's own
conversations, and administration reads and erases what was extracted from
them. They forward from one mixin because they share the same caller-derived
access key and the same erasure path -- deleting a conversation is the memory
erasure, not a second one that could drift from it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_runtime.memory.messages import AnswerReader
from harborrag_runtime.memory.presenters import memory_data

from ..schemas import AppResponse

if TYPE_CHECKING:
    from harborrag_core.ports.memory import MemoryScope
    from harborrag_core.security.grants import CallerAccess
    from harborrag_runtime.memory.access import MemoryAccess
    from harborrag_runtime.memory.administration import MemoryAdministrationService
    from harborrag_runtime.memory.directory import ConversationDirectoryService
    from harborrag_runtime.memory.messages import DocumentLookup


class MemoryAdminClientMixin:
    """Forward conversation, memory and erasure use cases."""

    _memory_admin: MemoryAdministrationService
    _conversation_directory: ConversationDirectoryService
    _document_lookup: DocumentLookup

    async def list_memories(
        self,
        access: MemoryAccess,
        *,
        scope: MemoryScope | None = None,
        limit: int = 20,
    ) -> AppResponse:
        """List the caller's long-term memories, optionally of one scope, as an ``AppResponse``."""
        memories = await self._memory_admin.list_memories(
            access.owner(),
            scopes=() if scope is None else (scope,),
            limit=limit,
        )
        return AppResponse(ok=True, data={"memories": [memory_data(memory) for memory in memories]})

    async def delete_memory(
        self,
        access: MemoryAccess,
        memory_id: str,
        *,
        shared_scopes: frozenset[MemoryScope] = frozenset(),
    ) -> AppResponse:
        """Delete one long-term memory the caller owns, or a shared scope in ``shared_scopes``."""
        await self._memory_admin.delete_memory(
            access.owner(), memory_id, shared_scopes=shared_scopes
        )
        return AppResponse(ok=True, data={"memory_id": memory_id, "deleted": True})

    async def erase_memory_session(self, access: MemoryAccess) -> AppResponse:
        """Erase one session's memories and report what was removed."""
        report = await self._memory_admin.erase_session(
            access.owner(),
            actor=access.principal_id,
        )
        return AppResponse(ok=True, data={"session_id": access.session_id, **report.as_dict()})

    async def erase_memory_user(self, access: MemoryAccess, user_id: str) -> AppResponse:
        """Erase every memory of ``user_id`` and report what was removed."""
        report = await self._memory_admin.erase_user(
            access.target(user_id),
            actor=access.principal_id,
        )
        return AppResponse(ok=True, data={"user_id": user_id, **report.as_dict()})

    async def list_conversations(
        self,
        access: MemoryAccess,
        *,
        cursor: str | None = None,
        limit: int = 20,
        title_query: str | None = None,
    ) -> AppResponse:
        """Return one page of the caller's own sessions, newest activity first."""
        return AppResponse(
            ok=True,
            data=await self._conversation_directory.list_conversations(
                access,
                cursor=cursor,
                limit=limit,
                title_query=title_query,
            ),
        )

    async def conversation_messages(
        self,
        access: MemoryAccess,
        *,
        cursor: str | None = None,
        limit: int = 20,
        caller: CallerAccess,
    ) -> AppResponse:
        """Return one page of one session's history, newest first.

        An answer made under another scope than the caller's scope in the tenant now, or
        that cites a document the caller can no longer read, is redacted: no text, no
        citations and ``redacted`` true.

        Args:
            access: The caller's own conversation key, with its session.
            cursor: ``next_cursor`` of the previous page.
            limit: Page size.
            caller: The caller and grants the request's key resolved to.

        Returns:
            ``items`` of messages and ``next_cursor``.

        Raises:
            HarborNotFoundError: The session does not exist or is not the caller's.
            HarborValidationError: The cursor is malformed or not from this session.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        return AppResponse(
            ok=True,
            data=await self._conversation_directory.messages(
                access,
                cursor=cursor,
                limit=limit,
                reader=AnswerReader.for_caller(caller, access.tenant_id, self._document_lookup),
            ),
        )

    async def rename_conversation(self, access: MemoryAccess, *, title: str) -> AppResponse:
        """Retitle one of the caller's conversations; blank clears the title."""
        return AppResponse(
            ok=True, data=await self._conversation_directory.rename(access, title=title)
        )

    async def delete_conversation(self, access: MemoryAccess) -> AppResponse:
        """Erase one conversation, its memories and their vector points."""
        return AppResponse(ok=True, data=await self._conversation_directory.delete(access))
