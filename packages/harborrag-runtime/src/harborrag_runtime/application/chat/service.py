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
    UnknownReferenceError,
)
from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.models.errors import HarborChatError
from harborrag_core.ports.control_plane import ProjectRepositoryPort
from harborrag_core.ports.conversation import (
    ConversationHistoryRepository,
    new_message_id,
)
from harborrag_core.ports.usage import ModelUsageRepository
from harborrag_engine.chat.scope import (
    SOURCE_SCOPE_FILTER,
    ConnectionCatalog,
    RetrievalScope,
    resolve_scope,
)
from harborrag_runtime.application.errors import failure_response
from harborrag_runtime.application.schemas import AppResponse
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory.access import MemoryAccess
from harborrag_runtime.memory.locks import SessionLocks
from harborrag_runtime.memory.messages import ExchangeRecord, record_exchange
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
from .preparation import ChatTurnResources, PreparedTurn, RuntimeProvider, prepare_turn
from .query_scope import ScopeCheck, ScopeHistory, check_query_scope, scope_history

if TYPE_CHECKING:
    from harborrag_core.models.chat import HarborChatResponse, HarborChatStreamChunk
    from harborrag_core.ports.config_store import ConfigProvider

logger = logging.getLogger("harborrag.runtime.application.chat.service")

_MODEL_FAILURES = (HarborChatError, HarborConnectionError, HarborUnavailableError)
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

        Classic checks the request's scope with a model call after retrieval and
        observes the graph per settings; instant does neither. In a session the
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
            HarborNotFoundError: The session does not exist for this caller.
            HarborValidationError: ``project_ids`` in a session, or a request the
                retrieval or prompt budget refuses.
            UnknownReferenceError: A project or connection does not exist.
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
            prepared = await prepare_turn(
                self._resources, query, identity, options, filters=scope.filters
            )
            history = await self._scope_history(identity, options)
            yield RetrievalFound(prepared.results)
            check = await self._check_scope(query, identity, options, history)
            refusal = check.refusal if check is not None else None
            numbering = CitationNumbering(
                () if refusal is not None else prepared.results,
                allowed_source_scopes=_allowed_source_scopes(scope),
            )
            pieces: list[str] = []
            call: ModelCall | None = None
            if refusal is not None:
                piece = numbering.feed(refusal)
                if piece:
                    pieces.append(piece)
                    yield AnswerDelta(piece)
            else:
                last_chunk: HarborChatStreamChunk | None = None
                stream = self._generate_stream(prepared, options)
                try:
                    async for chunk in stream:
                        last_chunk = chunk
                        if not chunk.text_delta:
                            continue
                        piece = numbering.feed(chunk.text_delta)
                        if piece:
                            pieces.append(piece)
                            yield AnswerDelta(piece)
                finally:
                    await _aclose(stream)
                    # A stream that reported usage and then failed is still accounted for,
                    # same as one that finished: the provider was already paid either way.
                    call = ModelCall.from_stream(
                        last_chunk,
                        usage=last_chunk.usage if last_chunk is not None else None,
                        finish_reason=(
                            last_chunk.finish_reason if last_chunk is not None else None
                        ),
                    )
                    await record_model_usage(self._resources.usage, identity, call)
            tail = numbering.finish()
            if tail:
                pieces.append(tail)
                yield AnswerDelta(tail)
            text = "".join(pieces)
            if not text.strip():
                raise ChatModelUnavailableError("The chat model returned no answer")
            citation_check = numbering.check()
            if citation_check is not None:
                self._telemetry.record_citation_check(citation_check)
            calls = _calls(check, call)
            completion = Completion(
                completion_id=new_message_id(),
                session_id=identity.session_id,
                trace_id=trace_id,
                mode=options.mode,
                answer=text,
                citations=numbering.citations(),
                usage=_usage(options, calls, citations_dropped=numbering.dropped),
            )
            if validate is not None:
                validate(completion)
            answer_tokens = call.usage.completion_tokens if call is not None else None
            await self._remember(query, identity, completion, answer_tokens)
            yield TurnCompleted(completion)

    async def _admit(
        self, tenant_id: str, principal_id: str, options: ChatExecutionOptions
    ) -> tuple[MemoryIdentity, RetrievalScope]:
        """Find the session and the scope it reads, refusing before any model call."""
        await self.validate_model(options.model, tenant_id=tenant_id)
        if options.session_id is None:
            projects = tuple(dict.fromkeys(options.project_ids))
            for project_id in projects:
                try:
                    await require_project(self._projects, project_id, tenant_id=tenant_id)
                except HarborNotFoundError as exc:
                    raise UnknownReferenceError(str(exc), {"field": "project_ids"}) from exc
        else:
            projects = await self._session_projects(tenant_id, principal_id, options)
        scope = await resolve_scope(
            self._catalog,
            tenant_id=tenant_id,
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
        return identity, scope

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
            raise HarborNotFoundError("Conversation session was not found")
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
        self, identity: MemoryIdentity, options: ChatExecutionOptions
    ) -> ScopeHistory | None:
        """Classic only: the history the scope check reads, read before any model call."""
        if options.mode != "classic":
            return None
        return await scope_history(self._resources, _access(identity))

    async def _check_scope(
        self,
        query: str,
        identity: MemoryIdentity,
        options: ChatExecutionOptions,
        history: ScopeHistory | None,
    ) -> ScopeCheck | None:
        """Classic only: the scope check's call and, out of scope, the refusal to answer with."""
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
            )
        except _MODEL_FAILURES as exc:
            raise ChatModelUnavailableError("The chat model is unavailable") from exc

    async def _generate_stream(
        self, prepared: PreparedTurn, options: ChatExecutionOptions
    ) -> AsyncIterator[HarborChatStreamChunk]:
        """Stream the answer model's chunks, mapping every provider failure the same way."""
        stream = self._resources.runtime().chat.stream(prepared.request, prompt=options.system)
        try:
            async for chunk in stream:
                yield chunk
        except _MODEL_FAILURES as exc:
            raise ChatModelUnavailableError("The chat model is unavailable") from exc
        finally:
            await _aclose(stream)

    async def _remember(
        self,
        query: str,
        identity: MemoryIdentity,
        completion: Completion,
        answer_tokens: int | None,
    ) -> None:
        """Store a session's exchange under the completion's id, with the answer's own tokens."""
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


async def _aclose(stream: object) -> None:
    """Close ``stream`` when it is an async generator, a no-op otherwise."""
    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        await aclose()


def _calls(
    check: ScopeCheck | None, call: ModelCall | None
) -> list[HarborChatResponse | ModelCall]:
    """The turn's model calls: the scope check, then the answer call, each when made."""
    calls: list[HarborChatResponse | ModelCall] = [check.response] if check is not None else []
    if call is not None:
        calls.append(call)
    return calls


def _allowed_source_scopes(scope: RetrievalScope) -> frozenset[str] | None:
    """The source scopes a turn may cite, or None when its scope reads the whole tenant."""
    allowed = scope.filters.get(SOURCE_SCOPE_FILTER)
    return frozenset(allowed) if isinstance(allowed, list) else None


def _usage(
    options: ChatExecutionOptions,
    calls: Sequence[HarborChatResponse | ModelCall],
    *,
    citations_dropped: int,
) -> CompletionUsage:
    """Total the tokens and cost of the turn's model calls; ``cost_usd`` is ``None`` when one is unpriced."""
    costs = [call.estimated_cost_usd for call in calls]
    return CompletionUsage(
        mode=options.mode,
        steps=1,
        prompt_tokens=sum(call.usage.prompt_tokens for call in calls),
        completion_tokens=sum(call.usage.completion_tokens for call in calls),
        reasoning_tokens=sum(call.usage.reasoning_tokens or 0 for call in calls),
        citations_dropped=citations_dropped,
        cost_usd=None if None in costs else sum(cost for cost in costs if cost is not None),
    )
