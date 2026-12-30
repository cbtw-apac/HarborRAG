"""Chat turns record their outcome and citation check as OpenTelemetry metrics."""

from __future__ import annotations

import contextlib
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from harborrag_core.contracts.errors import (
    HarborConfigurationError,
    HarborError,
    HarborSecretDecryptionError,
    HarborValidationError,
)
from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_runtime.application.chat import ChatApplicationService, ChatExecutionOptions
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import ConversationIdentity
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.observability.chat_telemetry import ChatTelemetry
from harborrag_runtime.testing.chat_fakes import (
    ChatScript,
    FakeChatFacade,
    FakeRetrievalFacade,
    FakeRuntime,
    tenant_reader,
)

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""

IDENTITY = ConversationIdentity("ACME", "svc-1", "session-1", "alice@example.com")
OPTIONS = ChatExecutionOptions(
    access=READER_ACCESS, session_id="session-1", user_id="alice@example.com"
)
PASSAGE = RetrievalResult(
    id="chk_1",
    text="Alex Example writes Python.",
    score=0.5,
    metadata={"document_id": "doc_1", "document_title": "Doc 1"},
)


async def _turn_points(chat: FakeChatFacade) -> dict[str, list[Any]]:
    """Run one turn over one retrieved passage and return the recorded metric points.

    A turn that fails raises its ``HarborError``, which only its metrics matter for here.
    """
    memory = InMemoryConversationMemory()
    await memory.create(IDENTITY)
    reader = InMemoryMetricReader()
    runtime = FakeRuntime(chat, FakeRetrievalFacade(results=(PASSAGE,)))
    service = ChatApplicationService(
        lambda: runtime,  # type: ignore[arg-type]
        RuntimeSettings(),
        memory=memory,
        telemetry=ChatTelemetry(meter=MeterProvider(metric_readers=[reader]).get_meter("t")),
    )
    with contextlib.suppress(HarborError):
        await service.complete("Hello", tenant_id="ACME", principal_id="svc-1", options=OPTIONS)
    data = reader.get_metrics_data()
    if data is None:
        return {}
    return {
        metric.name: list(metric.data.data_points)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def _turn_statuses(points: dict[str, list[Any]]) -> dict[str, int]:
    return {p.attributes["status"]: p.value for p in points["harborrag.chat.turns"]}


@pytest.mark.asyncio
async def test_an_empty_answer_ends_the_turn_as_an_error_without_a_citation_check() -> None:
    """An empty answer records an error turn and no citation check."""
    points = await _turn_points(FakeChatFacade(ChatScript(answer="")))

    assert _turn_statuses(points) == {"error": 1}
    assert "harborrag.chat.citation.checks" not in points


@pytest.mark.asyncio
async def test_an_answer_records_its_citation_check() -> None:
    """An answer records an ok turn and a passing citation check."""
    points = await _turn_points(FakeChatFacade(ChatScript(answer="Alex writes Python [1].")))

    assert _turn_statuses(points) == {"ok": 1}
    assert [dict(p.attributes) for p in points["harborrag.chat.citation.checks"]] == [
        {"result": "pass"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (HarborConfigurationError("chat model misconfigured"), "error"),
        (HarborSecretDecryptionError("secret key rotated"), "error"),
        (HarborValidationError("bad request"), "refused"),
    ],
)
async def test_a_failed_turn_is_refused_only_when_the_caller_can_fix_it(
    failure: Exception, status: str
) -> None:
    """A failed turn is recorded as refused only when the caller can fix it, else as an error."""
    points = await _turn_points(FakeChatFacade(ChatScript(failure=failure)))

    assert _turn_statuses(points) == {status: 1}
