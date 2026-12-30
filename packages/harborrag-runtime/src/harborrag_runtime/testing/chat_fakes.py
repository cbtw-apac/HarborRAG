"""Shared fakes for chat application-service tests.

Test support only: nothing in production imports this module.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass
from datetime import timedelta

from harborrag_core.base import utc_now
from harborrag_core.config_store import SettingsLevel
from harborrag_core.config_store.resolution import EffectiveSettings, EffectiveValue
from harborrag_core.contracts.errors import HarborUnavailableError, HarborValidationError
from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_core.models.chat import (
    HarborChatMessage,
    HarborChatRequest,
    HarborChatResponse,
    HarborChatStreamChunk,
    HarborChatUsage,
)
from harborrag_core.models.chat.enums import FinishReason, StreamEventType
from harborrag_core.ports.usage import ModelUsageRecord, ModelUsageTotals
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, GrantId, GroupId, TenantId, UserId
from harborrag_core.security.access_rules import scope_for
from harborrag_core.security.context import AccessContext, AccessScope
from harborrag_core.security.grants import (
    Caller,
    CallerAccess,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
)
from harborrag_engine.security.access_service import AccessRequest
from harborrag_runtime.chat import ChatPrompt
from harborrag_runtime.contracts import (
    EvidenceReadItem,
    EvidenceReadRequest,
    EvidenceReadResponse,
    RetrievalResponse,
)
from harborrag_runtime.retrieval.facades import KnowledgeFacade, RetrievalFacade
from harborrag_runtime.sdk import RetrievalLane


class FakeUsageRepository:
    """``ModelUsageRepository`` double that records, or refuses to record.

    Args:
        failure: Error every ``record`` raises instead of storing, or ``None`` to store.
    """

    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.records: list[ModelUsageRecord] = []

    async def record(self, usage: ModelUsageRecord) -> None:
        """Store the usage record, or raise the configured failure."""
        if self.failure is not None:
            raise self.failure
        self.records.append(usage)

    async def totals(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
        since: object = None,
    ) -> ModelUsageTotals:
        """Return the totals of the stored records."""
        del since
        matching = [
            record
            for record in self.records
            if record.tenant_id == tenant_id and (user_id is None or record.user_id == user_id)
        ]
        return ModelUsageTotals(
            requests=len(matching),
            prompt_tokens=sum(record.prompt_tokens for record in matching),
            completion_tokens=sum(record.completion_tokens for record in matching),
            total_tokens=sum(record.total_tokens for record in matching),
            estimated_cost_usd=sum(record.estimated_cost_usd or 0.0 for record in matching),
        )


@dataclass(frozen=True, slots=True)
class ChatScript:
    """What a ``FakeChatFacade`` answers, and how it fails.

    Attributes:
        failure: Error every completion raises, gate calls included, or ``None``.
        stream_failure: Error a stream raises after its first chunk, or ``None``.
        cost: Estimated cost each answer reports, or ``None``.
        answer: Text of every answer.
        scope: Scope every gate call answers.
        hold: Event every answer call waits for before it returns, or ``None``.
    """

    failure: Exception | None = None
    stream_failure: Exception | None = None
    cost: float | None = None
    answer: str = "Hello"
    scope: str = "knowledge"
    hold: asyncio.Event | None = None


class FakeChatFacade:
    """A chat model that answers scope-gate calls with ``scope`` and others with ``answer``.

    Gate calls are recorded in ``gate_requests`` and answer calls in ``requests``, so a
    test can tell which of a turn's model calls happened. ``answering`` is set as soon as
    an answer call waits on ``hold``. Citations are reported only for the sources an answer
    cites, so a test that needs them must have the model actually cite. ``validated`` holds
    ``(model, tenant_id)`` for every validation the app asked the runtime for, and
    ``allowed_models`` the names this fake accepts. Each field of the script is copied to an
    attribute of the same name, which a test may change between calls.

    Args:
        script: What the model answers and how it fails; the defaults when ``None``.
    """

    def __init__(self, script: ChatScript | None = None) -> None:
        script = script or ChatScript()
        self.answer = script.answer
        self.failure = script.failure
        self.stream_failure = script.stream_failure
        self.cost = script.cost
        self.scope = script.scope
        self.hold = script.hold
        self.answering = asyncio.Event()
        self.request: HarborChatRequest | None = None
        self.requests: list[HarborChatRequest] = []
        self.prompts: list[object] = []
        self.gate_requests: list[HarborChatRequest] = []
        self.validated: list[tuple[str | None, str]] = []
        self.allowed_models: set[str] = {"primary"}

    async def validate_model(self, model: str | None, *, tenant_id: str) -> None:
        """Remember the call and reject models outside the allowed set."""
        self.validated.append((model, tenant_id))
        if model is not None and model not in self.allowed_models:
            raise HarborValidationError(f"model {model!r} is not available", {"field": "model"})

    async def complete(
        self,
        request: HarborChatRequest,
        *,
        prompt: object | None = None,
    ) -> HarborChatResponse:
        """Return the scripted response, or raise the configured failure."""
        if self.failure is not None:
            raise self.failure
        if prompt is ChatPrompt.QUERY_GATE:
            self.gate_requests.append(request)
            text = json.dumps({"scope": self.scope})
        else:
            self.request = request
            self.requests.append(request)
            self.prompts.append(prompt)
            self.answering.set()
            if self.hold is not None:
                await self.hold.wait()
            text = self.answer
        return HarborChatResponse(
            id="chat-1",
            logical_model="primary",
            provider="mock",
            provider_model="mock-chat",
            deployment="internal-deployment",
            message=HarborChatMessage.assistant(text),
            finish_reason=FinishReason.STOP,
            usage=HarborChatUsage(
                prompt_tokens=2,
                completion_tokens=1,
                total_tokens=3,
            ),
            estimated_cost_usd=self.cost,
            provider_metadata={"private": "must not cross the API boundary"},
        )

    def stream(
        self,
        request: HarborChatRequest,
        *,
        prompt: object | None = None,
    ) -> AsyncIterator[HarborChatStreamChunk]:
        """Stream the scripted answer, mirroring ``complete``'s recording and failure behaviour."""
        self.request = request
        self.requests.append(request)
        self.prompts.append(prompt)
        return self._events()

    async def _events(self) -> AsyncIterator[HarborChatStreamChunk]:
        if self.failure is not None:
            raise self.failure
        self.answering.set()
        if self.hold is not None:
            await self.hold.wait()
        yield HarborChatStreamChunk(
            event=StreamEventType.TEXT_DELTA,
            logical_model="primary",
            provider="mock",
            provider_model="mock-chat",
            deployment="internal-deployment",
            text_delta=self.answer,
            # A provider that reports usage before it disconnects still gets accounted
            # for; carry it here so a ``stream_failure`` test can assert that.
            usage=(
                HarborChatUsage(prompt_tokens=2, completion_tokens=1, total_tokens=3)
                if self.stream_failure is not None
                else None
            ),
        )
        if self.stream_failure is not None:
            raise self.stream_failure
        yield HarborChatStreamChunk(
            event=StreamEventType.COMPLETED,
            logical_model="primary",
            provider="mock",
            provider_model="mock-chat",
            deployment="internal-deployment",
            finish_reason=FinishReason.STOP,
            usage=HarborChatUsage(prompt_tokens=2, completion_tokens=1, total_tokens=3),
            estimated_cost_usd=self.cost,
        )


def replayed(request: HarborChatRequest) -> list[str]:
    """Return the message contents, the last one reduced to the question it carries.

    Everything before the last message is replayed history, compared verbatim, which is
    what a window assertion is about. The last message is the assembled prompt, whose
    wording, such as evidence framing and routing guidance, belongs to the prompt layer and
    has its own tests. Comparing it verbatim here would make every window test a prompt
    test too.
    """
    contents = [str(message.content) for message in request.messages]
    contents[-1] = contents[-1].rsplit("Question: ", 1)[-1].strip()
    return contents


class FakeRetrievalFacade:
    """A retrieval facade that returns fixed ``results`` and records each request.

    ``check_request`` gives the caller its grants' scope in the request's tenant and skips
    the lookups that narrow to named projects and sources, so a named item outside the
    grants is never refused here. ``readable_documents`` finds every document readable. ACL
    tests use the real facade of ``CanarySearchWorld.runtime`` instead.

    Args:
        results: Results every search returns.
        diagnostics: Diagnostics every search returns, or none when ``None``.
    """

    def __init__(
        self,
        results: tuple[RetrievalResult, ...] = (),
        *,
        diagnostics: dict[str, object] | None = None,
    ) -> None:
        self.results = results
        self.request: object | None = None
        self.requests: list[object] = []
        self.diagnostics = diagnostics if diagnostics is not None else {}

    async def check_request(self, caller: CallerAccess, request: AccessRequest) -> AccessContext:
        """Return the caller's grants' scope in the request's tenant, without narrowing it."""
        tenant = request.tenant_id or caller.caller.tenant_id
        return AccessContext(
            principal_id=caller.caller.principal_id,
            tenant_id=tenant,
            scope=scope_for(caller.grants, tenant),
        )

    async def readable_documents(
        self, scope: AccessScope, document_ids: Collection[DocumentId]
    ) -> frozenset[DocumentId]:
        """Return every document asked about."""
        del scope
        return frozenset(document_ids)

    async def search(self, request: object) -> RetrievalResponse:
        """Remember the request and return the scripted retrieval response."""
        self.request = request
        self.requests.append(request)
        return RetrievalResponse(
            request_id="retrieval-1",
            lane=RetrievalLane.HYBRID,
            results=self.results,
            diagnostics=dict(self.diagnostics),
        )


def tenant_reader(tenant_id: str, *, user_id: str = "usr_reader") -> CallerAccess:
    """Return a person who may read the whole of ``tenant_id``, for tests that check no grants.

    Args:
        tenant_id: Tenant the person belongs to and reads.
        user_id: The person's user ID.

    Returns:
        A caller with one reader grant on the tenant, its key valid for a day.
    """
    tenant = TenantId(tenant_id)
    group_id = GroupId("grp_test_readers")
    return CallerAccess(
        caller=Caller(CallerKind.USER, UserId(user_id), tenant),
        key_id=ApiKeyId("key_test_reader"),
        group_ids=frozenset({group_id}),
        grants=(
            Grant(GrantId("gnt_test_reader"), group_id, ResourceRef(tenant), GrantRole.READER),
        ),
        key_expires_at=utc_now() + timedelta(days=1),
    )


def graph_diagnostics(*node_keys: str) -> dict[str, object]:
    """Build the ``graph_documents`` provenance a graph-observing search returns."""
    return {
        "graph_documents": [
            {
                "document_id": "document-1",
                "title": "Atlas Migration",
                "sections": ["Overview"],
                "related_results": [
                    {
                        "result_id": "chunk-1",
                        "nodes": [{"node_key": key, "node_kind": "Structure"} for key in node_keys],
                        "relations": [],
                    }
                ],
            }
        ]
    }


class FakeKnowledgeFacade:
    """A knowledge facade that finds no chunk and records each evidence read.

    ACL tests use the real facade of ``CanarySearchWorld.runtime`` instead.

    Attributes:
        requests: Every evidence read, in order.
    """

    requests: list[EvidenceReadRequest]

    def __init__(self) -> None:
        self.requests = []

    async def read_evidence(self, request: EvidenceReadRequest) -> EvidenceReadResponse:
        """Remember the request and answer every chunk it names unavailable."""
        self.requests.append(request)
        return EvidenceReadResponse(
            request_id="evidence-1",
            items=tuple(EvidenceReadItem(item.chunk_id, "unavailable") for item in request.items),
        )


class FakeRuntime:
    """The runtime handle chat reads, with a chat facade and retrieval and knowledge facades.

    Args:
        chat: Chat model double.
        retrieval: Retrieval facade, a ``FakeRetrievalFacade`` when ``None``. A test passes
            another, such as the real facade the canary search world builds.
        knowledge: Knowledge facade for evidence reads by ID, a ``FakeKnowledgeFacade`` when
            ``None``.
    """

    def __init__(
        self,
        chat: FakeChatFacade,
        retrieval: FakeRetrievalFacade | RetrievalFacade | None = None,
        *,
        knowledge: FakeKnowledgeFacade | KnowledgeFacade | None = None,
    ) -> None:
        self.chat = chat
        self.retrieval = retrieval or FakeRetrievalFacade()
        self.knowledge = knowledge or FakeKnowledgeFacade()

    async def aclose(self) -> None:
        """Do nothing."""
        return None


class FakeConfigProvider:
    """Resolves ``retrieval.top_k`` and ``retrieval.rerank`` by level, project before tenant.

    Args:
        overrides: ``retrieval.top_k`` by level label.
        rerank: ``retrieval.rerank`` by level label.
    """

    def __init__(
        self, overrides: dict[str, int] | None = None, rerank: dict[str, bool] | None = None
    ) -> None:
        self.overrides = overrides or {}
        self.rerank = rerank or {}
        self.unavailable = False

    async def effective(self, tenant_id: str, level: SettingsLevel) -> EffectiveSettings:
        """Return the effective settings, or raise when the store is unavailable."""
        del tenant_id
        if self.unavailable:
            raise HarborUnavailableError("settings store is unavailable")
        values = {
            "retrieval.top_k": _resolved(self.overrides, level, default=5),
            "retrieval.rerank": _resolved(self.rerank, level, default=False),
        }
        overridden = any(value.origin != "default" for value in values.values())
        return EffectiveSettings(1 if overridden else 0, values)


def _resolved(
    overrides: dict[str, int] | dict[str, bool], level: SettingsLevel, *, default: object
) -> EffectiveValue:
    for candidate in reversed(level.chain()):
        if str(candidate) in overrides:
            return EffectiveValue(overrides[str(candidate)], candidate.kind)
    return EffectiveValue(default, "default")
