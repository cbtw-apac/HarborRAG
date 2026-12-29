"""Chat use-case forwarding shared by application service implementations."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import replace

from harborrag_core.contracts.errors import HarborConnectionError
from harborrag_core.security.grants import CallerAccess
from harborrag_runtime.memory.access import MemoryAccess
from harborrag_runtime.memory.messages import AnswerReader, DocumentLookup

from ..memory import ConversationSessionService
from ..schemas import AppResponse
from .completion import TurnEvent
from .completion_request import (
    CompletionCaller,
    CompletionOutcome,
    CompletionRequest,
    ReplayKey,
    chat_options,
)
from .options import ChatExecutionOptions
from .replay import CompletionAttempt, check_replay
from .service import ChatApplicationService


class ChatClientMixin:
    """Expose chat operations from a composed chat application service."""

    _chat: ChatApplicationService
    _sessions: ConversationSessionService
    _document_lookup: DocumentLookup

    async def create_chat_session(  # noqa: PLR0913 - one component of the new session per argument
        self,
        *,
        tenant_id: str,
        principal_id: str,
        user_id: str | None = None,
        title: str | None = None,
        project_id: str | None = None,
    ) -> AppResponse:
        """Create a chat session scoped to ``project_id`` for its whole life.

        ``user_id`` owns the new conversation; ``None`` is the shared ``DEFAULT_USER``. The transport
        must pass the same end-user identity it later puts on
        ``ChatExecutionOptions``: the session is keyed by it, so creating as
        the credential and completing as the human would make every turn look
        like an unknown session. A caller's grants are not checked here; over HTTP
        ``start_chat_session`` checks them first.

        Args:
            tenant_id: The tenant the session belongs to.
            principal_id: The credential that creates it, kept for audit.
            user_id: The end user who owns it.
            title: Its title, if any.
            project_id: The project every turn reads; ``None`` reads the caller's whole scope.

        Returns:
            The new session.

        Raises:
            HarborNotFoundError: ``project_id`` does not exist in ``tenant_id``.
        """
        await self._chat.validate_project(project_id, tenant_id=tenant_id)
        return await self._sessions.create(
            tenant_id=tenant_id,
            principal_id=principal_id,
            user_id=user_id,
            title=title,
            project_id=project_id,
        )

    async def start_chat_session(
        self, owner: MemoryAccess, *, title: str | None, caller: CallerAccess
    ) -> AppResponse:
        """Create a chat session on a project the caller may read, before anything is stored.

        Args:
            owner: The session's tenant, principal and end user, and its project; no project
                reads the caller's whole scope.
            title: The session's title, if any.
            caller: The caller and grants the request's key resolved to.

        Returns:
            The new session.

        Raises:
            HarborNotFoundError: ``owner.project_id`` is unknown, in another tenant or
                outside the grants; the error is the same for every cause.
            HarborConnectionError: The chat service did not create the session.
        """
        await self._chat.check_project(
            caller, tenant_id=owner.tenant_id, project_id=owner.project_id
        )
        result = await self.create_chat_session(
            tenant_id=owner.tenant_id,
            principal_id=owner.principal_id,
            user_id=owner.user_id,
            title=title,
            project_id=owner.project_id,
        )
        if not result.ok:
            raise HarborConnectionError("Chat service is unavailable")
        return result

    async def complete_chat_request(
        self,
        request: CompletionRequest,
        *,
        caller: CompletionCaller,
        replay: ReplayKey,
        validate_body: Callable[[str], object],
    ) -> CompletionOutcome:
        """Answer one completion request once, replaying the stored answer for a repeated key.

        Mode and filters are refused before the key is claimed, and an admission failure
        releases it. A repeated ``replay.key`` with the same body, from a caller whose scope
        is still the same and who can still read every document the answer cites, returns the
        stored completion without a model call.

        Args:
            request: The question and its narrowing.
            caller: Who asks, from verified claims.
            replay: The idempotency key and the hash of the request body.
            validate_body: Checks the completion JSON against the transport's response model
                and raises when it does not fit. It runs before a session stores the exchange,
                so a rejected answer leaves no history; the key is recorded as failed instead
                of completed, and the error propagates.

        Returns:
            The completion as JSON, and whether it was replayed.

        Raises:
            ModeUnavailableError: ``request.mode`` is ``advanced`` or ``auto``.
            HarborValidationError: ``request.filters`` cannot be applied, or the key was
                used with another body or by the caller with other grants, or its stored
                answer cites a document the caller can no longer read.
            HarborAuthorizationUnavailableError: The permission store could not be read.
            CompletionInProgressError: The first request with the key is still being answered.
            HarborConflictError: The first request with the key failed.
            HarborConnectionError: The turn ended without its answer.
        """
        options = chat_options(request, user_id=caller.user_id, access=caller.access)
        attempt, stored = await self._claimed(caller, replay)
        if stored is not None:
            return CompletionOutcome(stored, replayed=True)
        completion = await attempt.settle(
            self._chat.answer(
                request.message,
                tenant_id=caller.tenant_id,
                principal_id=caller.principal_id,
                options=replace(options, streaming=False),
                validate=lambda answered: validate_body(answered.body()),
            )
        )
        body = completion.body()
        await attempt.finish(body, session_id=completion.session_id)
        return CompletionOutcome(body, replayed=False)

    async def stream_chat_request(
        self,
        request: CompletionRequest,
        *,
        caller: CompletionCaller,
        replay: ReplayKey,
        validate_body: Callable[[str], object],
    ) -> CompletionOutcome | AsyncIterator[TurnEvent]:
        """Answer one completion request as live events, or the stored outcome when replayed.

        Mirrors ``complete_chat_request``'s idempotency semantics, its check of the caller's
        scope and cited documents included: a repeated ``replay.key`` with the same body
        returns a ``CompletionOutcome`` without a model call, same as the non-streaming path
        -- there is no live turn to relay for a replayed answer. Otherwise the turn's first
        event is awaited here, before this returns, so admission failures surface before
        streaming. Model failures are reported in the live event stream.

        Args:
            request: The question and its narrowing.
            caller: Who asks, from verified claims.
            replay: The idempotency key and the hash of the request body.
            validate_body: Checks the completion JSON against the transport's response
                model and raises when it does not fit, same as ``complete_chat_request``.

        Returns:
            The stored outcome when replayed, or the turn's events as they happen.

        Raises:
            ModeUnavailableError: ``request.mode`` is ``advanced`` or ``auto``.
            HarborValidationError: ``request.filters`` cannot be applied, or the key was
                used with another body or by the caller with other grants, or its stored
                answer cites a document the caller can no longer read.
            HarborAuthorizationUnavailableError: The permission store could not be read.
            CompletionInProgressError: The first request with the key is still being answered.
            HarborConflictError: The first request with the key failed.
            HarborConnectionError: The turn ended without its answer.
        """
        options = chat_options(request, user_id=caller.user_id, access=caller.access)
        attempt, stored = await self._claimed(caller, replay)
        if stored is not None:
            return CompletionOutcome(stored, replayed=True)
        events = attempt.relay(
            self._chat.answer(
                request.message,
                tenant_id=caller.tenant_id,
                principal_id=caller.principal_id,
                options=options,
                validate=lambda answered: validate_body(answered.body()),
            )
        )
        # Admission and retrieval errors remain HTTP errors. Model calls start
        # only after the transport can send heartbeats and enforce its deadline.
        first = await anext(events)

        async def _rest() -> AsyncIterator[TurnEvent]:
            async with contextlib.aclosing(events):
                yield first
                async for event in events:
                    yield event

        return _rest()

    async def _claimed(
        self, caller: CompletionCaller, replay: ReplayKey
    ) -> tuple[CompletionAttempt, str | None]:
        """Claim the replay key for the caller's scope, with the answer it already holds, if any.

        A stored answer is returned only when the caller can still read every document it
        cites, however the answer is then delivered.
        """
        reader = AnswerReader.for_caller(caller.access, caller.tenant_id, self._document_lookup)
        attempt = CompletionAttempt(
            self._sessions,
            caller.tenant_id,
            caller.user_id or caller.principal_id,
            replay.key,
            replay.claim_hash(reader.fingerprint),
        )
        stored = await attempt.claim()
        if stored is not None:
            await check_replay(stored, reader)
        return attempt, stored

    async def chat_session_exists(
        self,
        session_id: str,
        *,
        tenant_id: str,
        principal_id: str,
        user_id: str | None = None,
    ) -> bool:
        """Report whether the caller owns the chat session ``session_id``."""
        return await self._sessions.exists(
            session_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            user_id=user_id,
        )

    async def chat_completion(
        self,
        query: str,
        *,
        tenant_id: str,
        principal_id: str,
        options: ChatExecutionOptions,
    ) -> AppResponse:
        """Answer one question as the explorer completion body; see ``ChatApplicationService``.

        Args:
            query: The question.
            tenant_id: The tenant whose corpus answers it.
            principal_id: Who asks.
            options: Caller, mode, model, scope and session of the turn.

        Returns:
            The completion body, or the unavailable-service envelope.

        Raises:
            HarborError: The turn was refused or failed; see ``ChatApplicationService.answer``.
        """
        return await self._chat.complete(
            query,
            tenant_id=tenant_id,
            principal_id=principal_id,
            options=options,
        )

    def chat_answer(
        self,
        query: str,
        *,
        tenant_id: str,
        principal_id: str,
        options: ChatExecutionOptions,
    ) -> AsyncGenerator[TurnEvent, None]:
        """Run one turn as events; see ``ChatApplicationService.answer``."""
        return self._chat.answer(
            query,
            tenant_id=tenant_id,
            principal_id=principal_id,
            options=options,
        )
