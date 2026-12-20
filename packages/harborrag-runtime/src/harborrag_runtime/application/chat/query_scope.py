"""Fail-closed request-scope admission, before answer generation or SSE headers."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.models.chat import (
    HarborChatMessage,
    HarborChatMetadata,
    HarborChatRequest,
    HarborChatResponse,
)
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_core.ports.conversation import ConversationIdentity
from harborrag_core.ports.usage import ModelUsageRecord
from harborrag_runtime.chat import ChatPrompt
from harborrag_runtime.memory.access import MemoryAccess
from harborrag_runtime.memory.messages import made_under_other_access

from .preparation import ChatTurnResources

logger = logging.getLogger("harborrag.runtime.application.chat.query_scope")

SCOPE_HISTORY_EXCHANGES = 3
"""Exchanges of the session the scope check sees."""
SCOPE_HISTORY_MAX_CHARS = 4000
"""Characters kept of each side of an exchange the scope check sees."""
SCOPE_CHECK_MAX_TOKENS = 512
"""Output tokens the scope check may use, enough for a reasoning model to decide."""


class ScopeDecision(BaseModel):
    """The model's one-field verdict on whether a request is in scope."""

    model_config = ConfigDict(extra="forbid")
    scope: Literal["knowledge", "conversation", "unsupported"]


OUT_OF_SCOPE = (
    "This assistant answers questions about indexed knowledge and this conversation. "
    "It cannot create unrelated content; ask about a source or provide relevant material."
)


type ScopeHistory = list[dict[str, str]]


@dataclass(frozen=True, slots=True)
class ScopeCheck:
    """The scope check's model call, and the refusal to answer with when out of scope.

    Attributes:
        response: The scope check's model call.
        refusal: The text to answer with; None when the request is in scope.
    """

    response: HarborChatResponse
    refusal: str | None = None


async def scope_history(
    resources: ChatTurnResources, access: MemoryAccess, *, reader_fingerprint: str
) -> ScopeHistory:
    """Return the session's last exchanges for the scope check; none for a one-off.

    The read is the scope check's own, and a store failure propagates, so the check fails
    closed. An answer made under other access than ``reader_fingerprint`` names, or stored
    before access control, is sent as ``""``. Its question is sent as stored.

    Args:
        resources: The turn's ports.
        access: The caller's own conversation key, with its session.
        reader_fingerprint: ``caller_scope_fingerprint`` of the caller asking now.

    Returns:
        One ``user`` and ``assistant`` pair per exchange, oldest first, each side cut to
        ``SCOPE_HISTORY_MAX_CHARS``.
    """
    if access.session_id is None:
        return []
    turns = await resources.memory.recent(
        ConversationIdentity(
            tenant_id=access.tenant_id,
            principal_id=access.principal_id,
            session_id=access.session_id,
            user_id=access.user_id,
        ),
        limit=SCOPE_HISTORY_EXCHANGES,
    )
    return [
        {
            "user": turn.user_content[:SCOPE_HISTORY_MAX_CHARS],
            "assistant": ""
            if made_under_other_access(turn.access_fingerprint, reader_fingerprint)
            else turn.assistant_content[:SCOPE_HISTORY_MAX_CHARS],
        }
        for turn in turns
    ]


async def check_query_scope(  # noqa: PLR0913 - the check's inputs, then the call's options
    resources: ChatTurnResources,
    query: str,
    access: MemoryAccess,
    *,
    history: ScopeHistory,
    model: str | None,
    trace_id: str | None = None,
    key_id: str | None = None,
) -> ScopeCheck:
    """Ask the model whether a request is about indexed knowledge or the conversation.

    Makes the model call and nothing else that can fail before it, so a caller can treat
    the call as started once this is awaited. The call asks for at most
    ``SCOPE_CHECK_MAX_TOKENS``, because reasoning models can consume a smaller output budget
    before producing even a one-field decision. Admission is a real model call even when
    rejected, so its usage is recorded separately. The completion's cost scope remains
    answer generation, not admission.

    Args:
        resources: The turn's ports.
        query: The question.
        access: The caller, for the call's metadata and the usage record.
        history: The session's last exchanges, from ``scope_history``.
        model: The logical model; ``None`` is the default.
        trace_id: The request's trace id, put on the model call.
        key_id: The public ID of the caller's key, put on the model call. Never the key.

    Returns:
        The model call, with the refusal text when the request is out of scope.

    Raises:
        HarborUnavailableError: The model's decision could not be read.
    """
    response = await resources.runtime().chat.complete(
        HarborChatRequest(
            messages=(
                HarborChatMessage.user(json.dumps({"query": query, "recent_history": history})),
            ),
            logical_model=model,
            max_tokens=SCOPE_CHECK_MAX_TOKENS,
            sensitive=True,
            metadata=HarborChatMetadata(
                trace_id=trace_id,
                tenant_id=access.tenant_id,
                user_id=access.user_id,
                conversation_id=access.session_id,
                key_id=key_id,
            ),
        ),
        prompt=ChatPrompt.QUERY_GATE,
    )
    if resources.usage is not None:
        try:
            await resources.usage.record(
                ModelUsageRecord(
                    tenant_id=access.tenant_id,
                    user_id=access.user_id,
                    principal_id=access.principal_id,
                    session_id=access.session_id,
                    logical_model=response.logical_model,
                    provider=response.provider,
                    provider_model=response.provider_model,
                    prompt_tokens=response.usage.prompt_tokens,
                    completion_tokens=response.usage.completion_tokens,
                    total_tokens=response.usage.total_tokens,
                    estimated_cost_usd=response.estimated_cost_usd,
                    finish_reason="query_scope_gate",
                )
            )
        except Exception as error:  # noqa: BLE001 - accounting cannot override admission
            log_failure(
                logger,
                "chat.query_scope_usage_not_recorded",
                error,
                FailureKind.EXPECTED,
                tenant_id=access.tenant_id,
            )
    try:
        decision = ScopeDecision.model_validate_json(response.text)
    except ValidationError:
        raise HarborUnavailableError(
            "Request scope could not be determined; please retry"
        ) from None
    return ScopeCheck(response, OUT_OF_SCOPE if decision.scope == "unsupported" else None)
