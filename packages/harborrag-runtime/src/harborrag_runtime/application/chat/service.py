"""Application service for authenticated, retrieval-grounded chat completion."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from harborrag_core.contracts.errors import (
    ChatModelUnavailableError,
    HarborAuthError,
    HarborConflictError,
    HarborConnectionError,
    HarborError,
    HarborNoIndexedContentError,
    HarborNotFoundError,
    HarborSecurityError,
    HarborUnavailableError,
    HarborValidationError,
)
from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.models.errors import HarborModelError
from harborrag_core.ports.control_plane import ProjectRepositoryPort
from harborrag_core.ports.conversation import (
    ConversationHistoryRepository,
    new_message_id,
)
from harborrag_core.ports.usage import ModelUsageRepository
from harborrag_core.schemas.ids import ProjectId, TenantId
from harborrag_core.security.access_rules import NOT_FOUND_MESSAGE, Action, Narrowing
from harborrag_core.security.context import AccessContext
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.chat.scope import ConnectionCatalog, resolve_scope
from harborrag_engine.security.access_admin_reach import invalid_credentials
from harborrag_engine.security.access_service import AccessRequest
from harborrag_runtime.application.errors import failure_response
from harborrag_runtime.application.schemas import AppResponse
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory.access import MemoryAccess
from harborrag_runtime.memory.locks import SessionLocks
from harborrag_runtime.memory.messages import (
    ExchangeRecord,
    caller_scope_fingerprint,
    record_exchange,
)
from harborrag_runtime.memory.projects import require_project
from harborrag_runtime.memory.titles import conversation_title
from harborrag_runtime.memory.usage import ModelCall, record_model_usage
from harborrag_runtime.observability.chat_telemetry import (
    ChatTelemetry,
    ChatTurnStatus,
    shared_chat_telemetry,
)

from .citations import CitationNumbering
from .completion import (
    AnswerDelta,
    Completion,
    CompletionUsage,
    RetrievalFound,
    TurnCompleted,
    TurnEvent,
)
from .options import ChatExecutionOptions
from .preparation import (
    ChatTurnResources,
    PreparedTurn,
    RuntimeProvider,
    TurnScope,
    prepare_turn,
)
from .query_scope import ScopeCheck, ScopeHistory, check_query_scope, scope_history

if TYPE_CHECKING:
    from harborrag_core.models.chat import HarborChatResponse
    from harborrag_core.ports.config_store import ConfigProvider

logger = logging.getLogger("harborrag.runtime.application.chat.service")

_MODEL_FAILURES = (HarborModelError, HarborConnectionError, HarborUnavailableError)
_CALLER_FAILURES = (
    HarborValidationError,
    HarborNotFoundError,
    HarborNoIndexedContentError,
    HarborConflictError,
    HarborSecurityError,
    HarborAuthError,
)
"""Failures that end a chat turn as ``refused``: the API answers each with a 4xx status."""


class ChatApplicationService:
    """Ground chat completions in retrieved evidence and project the result.

    Completions are serialized per session, so building the context and appending the
    exchange cannot interleave across concurrent requests or SQL-backed workers.

    Args:
        runtime_provider: Returns the runtime that retrieves and calls the chat model.
        settings: Process settings holding the chat retrieval policy.
        memory: Conversation history store.
        projects: Project lookup; ``None`` skips project checks.
        locks: Per-session locks; built over ``memory`` when omitted.
        usage: Model usage ledger, when the deployment keeps one.
        config: Runtime settings provider for per-project retrieval overrides.
        catalog: Connection catalog that resolves a request's scope.
        telemetry: Records each turn's outcome, timings and citation check.
    """

    def __init__(  # noqa: PLR0913 - one keyword-only collaborator per injected port
        self,
        runtime_provider: RuntimeProvider,
        settings: RuntimeSettings,
        *,
        memory: ConversationHistoryRepository,
        projects: ProjectRepositoryPort | None = None,
        locks: SessionLocks | None = None,
        usage: ModelUsageRepository | None = None,
        config: ConfigProvider | None = None,
        catalog: ConnectionCatalog | None = None,
        telemetry: ChatTelemetry | None = None,
    ) -> None:
        self._resources = ChatTurnResources(
            runtime_provider=runtime_provider,
            settings=settings,
            memory=memory,
            usage=usage,
            config=config,
        )
        self._projects = projects
        self._catalog = catalog
        self._locks = locks or SessionLocks(memory)
        self._telemetry = telemetry or shared_chat_telemetry()

    async def validate_model(self, model: str | None, *, tenant_id: str) -> None:
        """Reject a model name this tenant may not use, before the turn starts.

        The runtime owns the rule because only it can see both a tenant's own
        catalog and the process-wide one. Callers ask up front so a rejected
        name is a validation failure rather than a provider error mid-stream.
        """
        await self._resources.runtime().chat.validate_model(model, tenant_id=tenant_id)

    async def validate_project(self, project_id: str | None, *, tenant_id: str) -> None:
        """Reject a project this tenant does not have.

        Args:
            project_id: The project the turn reads. None reads no project.
            tenant_id: The tenant the project must belong to.

        Raises:
            HarborNotFoundError: ``project_id`` does not exist in ``tenant_id``.
        """
        await require_project(self._projects, project_id, tenant_id=tenant_id)

    async def check_project(
        self, caller: CallerAccess, *, tenant_id: str, project_id: str | None
    ) -> None:
        """Refuse a project the caller may not read, before anything about it is read.

        Args:
            caller: The caller and grants the request's key resolved to.
            tenant_id: The tenant the project must belong to.
            project_id: The project to check; ``None`` checks only the tenant.

        Raises:
            HarborNotFoundError: The project is unknown, in another tenant or outside the
                grants; the error is the same for every cause.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        await self._narrowed(caller, tenant_id, () if project_id is None else (project_id,))

    async def complete(
        self,
        query: str,
        *,
        tenant_id: str,
        principal_id: str,
        options: ChatExecutionOptions,
    ) -> AppResponse:
        """Answer one question and return the explorer completion body.

        Args:
            query: The question.
            tenant_id: The tenant whose corpus answers it.
            principal_id: Who asks.
            options: Mode, model, scope and session of the turn.

        Returns:
            The completion body, or the unavailable-service envelope.

        Raises:
            HarborError: As ``answer`` raises; any other failure is answered as an
                unavailable chat service.
        """
        events = self.answer(query, tenant_id=tenant_id, principal_id=principal_id, options=options)
        try:
            async with contextlib.aclosing(events):
                async for event in events:
                    if isinstance(event, TurnCompleted):
                        return AppResponse(ok=True, data=event.completion.data())
        except HarborError:
            raise
        except Exception as exc:  # noqa: BLE001 - stable application envelope
            return failure_response(logger, exc, "generate chat completion")
        raise RuntimeError("a chat turn ended without its completion")

    async def answer(
        self,
        query: str,
        *,
        tenant_id: str,
        principal_id: str,
        options: ChatExecutionOptions,
        validate: Callable[[Completion], object] | None = None,
    ) -> AsyncGenerator[TurnEvent, None]:
        """Run one turn, yielding the passages found, the answer text, then the completion.

        Classic checks the request's scope with a model call after retrieval; instant
        does not. Both search the caller's narrowed scope flat. In a session the
        exchange is stored under the completion's id before ``TurnCompleted``; a
        one-off question stores nothing. Every check that can refuse the turn runs
        before any model call. ``validate`` sees the completion before it is stored;
        when it raises, nothing is stored and its error propagates. Each turn's
        outcome, timings and citation check are recorded as telemetry.

        Args:
            query: The question.
            tenant_id: The tenant whose corpus answers it.
            principal_id: Who asks.
            options: Mode, model, scope and session of the turn.
            validate: Checks the completion before it is stored.

        Yields:
            TurnEvent: The passages found, the answer text, then the completion.

        Raises:
            HarborAuthError: ``options.access`` is ``None``; nothing was read.
            HarborNotFoundError: The session does not exist for this caller, or a project
                or connection is unknown or outside the caller's grants. The error is the
                same for every cause.
            HarborValidationError: ``project_ids`` in a session, or a request the
                retrieval or prompt budget refuses.
            GraphSearchClosedError: A filter needs graph search, which is closed.
            ConnectionOutOfScopeError: A connection sits outside the scope's projects.
            HarborNoIndexedContentError: Nothing is indexed in the scope.
            ConversationTurnBusyError: Another turn is answering in the session.
            ChatModelUnavailableError: The chat model did not answer, or answered nothing.
            HarborConnectionError: The answer could not be stored in the session.
        """
        turn = self._telemetry.start_turn(options.mode, tenant_id=tenant_id)
        events = self._answer(
            query,
            tenant_id=tenant_id,
            principal_id=principal_id,
            options=options,
            validate=validate,
        )
        try:
            async with contextlib.aclosing(events):
                async for event in events:
                    if isinstance(event, AnswerDelta):
                        turn.answered()
                    elif isinstance(event, TurnCompleted):
                        turn.finish(ChatTurnStatus.OK)
                    yield event
        except GeneratorExit:
            turn.finish(ChatTurnStatus.CANCELLED)
            raise
        except Exception as exc:
            turn.finish(_failure_status(exc))
            raise
        except BaseException:
            turn.finish(ChatTurnStatus.CANCELLED)
            raise

    async def _answer(
        self,
        query: str,
        *,
        tenant_id: str,
        principal_id: str,
        options: ChatExecutionOptions,
        validate: Callable[[Completion], object] | None,
    ) -> AsyncGenerator[TurnEvent, None]:
        """Run one turn as ``answer`` describes, without its turn telemetry."""
        trace_id = options.trace_id or uuid4().hex
        options = replace(options, trace_id=trace_id)
        identity, scope = await self._admit(tenant_id, principal_id, options)
        async with self._turn(identity):
            prepared = await prepare_turn(self._resources, query, identity, options, scope=scope)
            history = await self._scope_history(identity, options, scope.fingerprint)
            yield RetrievalFound(prepared.results)
            check = await self._check_scope(query, identity, options, history)
            refusal = check.refusal if check is not None else None
            response = (
                await self._generate(prepared, identity, options) if refusal is None else None
            )
            numbering = CitationNumbering(() if response is None else prepared.results)
            text = numbering.feed(response.text if response is not None else refusal or "")
            text += numbering.finish()
            if not text.strip():
                raise ChatModelUnavailableError("The chat model returned no answer")
            citation_check = numbering.check()
            if citation_check is not None:
                self._telemetry.record_citation_check(citation_check)
            yield AnswerDelta(text)
            calls = [check.response] if check is not None else []
            if response is not None:
                calls.append(response)
            completion = Completion(
                completion_id=new_message_id(),
                session_id=identity.session_id,
                trace_id=trace_id,
                mode=options.mode,
                answer=text,
                citations=numbering.citations(),
                usage=_usage(options, calls),
            )
            if validate is not None:
                validate(completion)
            answer_tokens = response.usage.completion_tokens if response is not None else None
            await self._remember(query, identity, completion, answer_tokens, scope.fingerprint)
            yield TurnCompleted(completion)

    async def _admit(
        self, tenant_id: str, principal_id: str, options: ChatExecutionOptions
    ) -> tuple[MemoryIdentity, TurnScope]:
        """Find the session and what the turn may read, refusing before any model call.

        A turn without a caller is refused before anything is read. The turn's projects,
        those of its connections included, are narrowed into the caller's grants before any
        connection is looked up. The scope also carries ``caller_scope_fingerprint`` of the
        caller, which the turn's answer is stored under and its replayed history matched
        against.
        """
        if options.access is None:
            raise invalid_credentials()
        fingerprint = caller_scope_fingerprint(options.access, tenant_id)
        await self.validate_model(options.model, tenant_id=tenant_id)
        if options.session_id is None:
            projects = tuple(dict.fromkeys(options.project_ids))
        else:
            projects = await self._session_projects(tenant_id, principal_id, options)
        named = (*projects, *(ref.partition("/")[0] for ref in options.connections))
        scope = await resolve_scope(
            self._catalog,
            access=await self._narrowed(options.access, tenant_id, named),
            projects=projects,
            connections=options.connections,
            filters=options.filters,
        )
        identity = MemoryIdentity.build(
            tenant_id=tenant_id,
            principal_id=principal_id,
            session_id=options.session_id,
            user_id=options.user_id,
            project_id=scope.project_id,
        )
        return identity, TurnScope(scope, fingerprint)

    async def _narrowed(
        self, caller: CallerAccess, tenant_id: str, projects: Sequence[str]
    ) -> AccessContext:
        """Return the caller's scope in ``tenant_id``, narrowed to ``projects`` when it names any."""
        return await self._resources.runtime().retrieval.check_request(
            caller,
            AccessRequest(
                Action.SEARCH,
                TenantId(tenant_id),
                Narrowing(project_ids=frozenset(ProjectId(project_id) for project_id in projects)),
            ),
        )

    async def _session_projects(
        self, tenant_id: str, principal_id: str, options: ChatExecutionOptions
    ) -> tuple[str, ...]:
        """Return the project the session was created for, refusing ``project_ids`` in a session."""
        if options.project_ids:
            raise HarborValidationError(
                "project_ids are for one-off questions; a session reads its own project",
                {"field": "project_ids"},
            )
        assert options.session_id is not None
        owner = MemoryIdentity.build(
            tenant_id=tenant_id,
            principal_id=principal_id,
            session_id=options.session_id,
            user_id=options.user_id,
        ).conversation()
        session = await self._resources.memory.get_conversation(owner)
        if session is None:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        return (session.project_id,) if session.project_id else ()

    @asynccontextmanager
    async def _turn(self, identity: MemoryIdentity) -> AsyncIterator[None]:
        """Hold the session for the turn, refusing at once when another turn holds it."""
        if identity.session_id is None:
            yield
            return
        async with self._locks.hold(identity.conversation(), wait=False):
            yield

    async def _scope_history(
        self, identity: MemoryIdentity, options: ChatExecutionOptions, fingerprint: str
    ) -> ScopeHistory | None:
        """Read the history the classic scope check reads, before any model call.

        Answers made under another fingerprint than ``fingerprint`` are sent empty. Other
        modes run no scope check and get ``None``.
        """
        if options.mode != "classic":
            return None
        return await scope_history(
            self._resources, _access(identity), reader_fingerprint=fingerprint
        )

    async def _check_scope(
        self,
        query: str,
        identity: MemoryIdentity,
        options: ChatExecutionOptions,
        history: ScopeHistory | None,
    ) -> ScopeCheck | None:
        """Run the classic scope check, returning its call and any refusal to answer with.

        Without ``history`` no check runs, and the result is ``None``.
        """
        if history is None:
            return None
        try:
            return await check_query_scope(
                self._resources,
                query,
                _access(identity),
                history=history,
                model=options.model,
                trace_id=options.trace_id,
                key_id=options.key_id,
            )
        except _MODEL_FAILURES as exc:
            raise ChatModelUnavailableError("The chat model is unavailable") from exc

    async def _generate(
        self, prepared: PreparedTurn, identity: MemoryIdentity, options: ChatExecutionOptions
    ) -> HarborChatResponse:
        """Call the answer model and account for the call, whatever it answered."""
        try:
            response = await self._resources.runtime().chat.complete(
                prepared.request, prompt=options.system
            )
        except _MODEL_FAILURES as exc:
            raise ChatModelUnavailableError("The chat model is unavailable") from exc
        await record_model_usage(self._resources.usage, identity, ModelCall.from_response(response))
        return response

    async def _remember(
        self,
        query: str,
        identity: MemoryIdentity,
        completion: Completion,
        answer_tokens: int | None,
        access_fingerprint: str,
    ) -> None:
        """Store a session's exchange under the completion's id, with the answer's own tokens.

        The answer is stored with ``access_fingerprint``, so history shows it only while
        the reader's scope keeps that fingerprint.
        """
        if identity.session_id is None:
            return
        owner = identity.conversation()
        try:
            await record_exchange(
                self._resources.memory,
                owner,
                ExchangeRecord(
                    question=query,
                    answer=completion.answer,
                    mode=completion.mode,
                    trace_id=completion.trace_id,
                    citations=completion.citations,
                    completion_tokens=answer_tokens,
                    answer_id=completion.completion_id,
                    access_fingerprint=access_fingerprint,
                ),
            )
        except HarborError:
            raise
        except Exception as exc:
            raise HarborConnectionError(
                "The answer could not be stored in the session's history"
            ) from exc
        await conversation_title(self._resources.memory, owner, prompt=query)


def _failure_status(error: Exception) -> ChatTurnStatus:
    """Return ``REFUSED`` for a failure the caller can fix and ``ERROR`` for any other.

    A caller fixes a bad request, a missing or busy resource, an empty scope or a denied
    credential. A configuration, secret, deadline, rate-limit or backend failure is the
    server's.
    """
    return ChatTurnStatus.REFUSED if isinstance(error, _CALLER_FAILURES) else ChatTurnStatus.ERROR


def _access(identity: MemoryIdentity) -> MemoryAccess:
    """Return the memory access key of ``identity``."""
    return MemoryAccess(
        tenant_id=identity.tenant_id,
        principal_id=identity.principal_id,
        user_id=identity.user_id,
        project_id=identity.project_id,
        session_id=identity.session_id,
    )


def _usage(options: ChatExecutionOptions, calls: Sequence[HarborChatResponse]) -> CompletionUsage:
    """Total the tokens and cost of the turn's model calls; ``cost_usd`` is ``None`` when one is unpriced."""
    costs = [call.estimated_cost_usd for call in calls]
    return CompletionUsage(
        mode=options.mode,
        steps=1,
        prompt_tokens=sum(call.usage.prompt_tokens for call in calls),
        completion_tokens=sum(call.usage.completion_tokens for call in calls),
        reasoning_tokens=sum(call.usage.reasoning_tokens or 0 for call in calls),
        cost_usd=None if None in costs else sum(cost for cost in costs if cost is not None),
    )
