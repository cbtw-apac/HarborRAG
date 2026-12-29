"""Application-service tests for runtime-backed, retrieval-grounded chat completions."""

from __future__ import annotations

import pytest

from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_runtime.application.chat import ChatExecutionOptions
from harborrag_runtime.application.chat.presenters import citation_marker
from harborrag_runtime.application.composition.factories import AppServiceFactories
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.testing.chat_fakes import (
    ChatScript,
    FakeChatFacade,
    FakeRetrievalFacade,
    FakeRuntime,
    replayed,
    tenant_reader,
)

from ..application_fixtures import FakeComposition

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""


async def _options(
    service: AppService,
    *,
    tenant_id: str = "ACME",
    principal_id: str = "reader-1",
) -> ChatExecutionOptions:
    created = await service.create_chat_session(
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    return ChatExecutionOptions(access=READER_ACCESS, session_id=str(created.data["session_id"]))


@pytest.mark.asyncio
async def test_chat_completion_attaches_access_metadata_and_projects_response() -> None:
    """Project the response with access metadata, citations and usage for the cited source.

    The answer cites the one retrieved source, so the projected citations are non-empty: only
    sources an answer actually cites are reported. Usage covers the scope check's call and the
    answer's call, two tokens in and one out each.
    """
    results = (
        RetrievalResult(
            id="chunk-1",
            text="HarborRAG is a retrieval-augmented generation platform.",
            score=0.9,
            metadata={"document_id": "doc-1"},
        ),
    )
    answer = f"Grounded in {citation_marker(1, results[0])}."
    chat = FakeChatFacade(ChatScript(answer=answer))
    runtime = FakeRuntime(chat, FakeRetrievalFacade(results))
    service = AppService(
        FakeComposition({"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: runtime,  # type: ignore[arg-type]
        ),
    )
    options = await _options(service)

    response = await service.chat_completion(
        "Hello",
        tenant_id="ACME",
        principal_id="reader-1",
        options=options,
    )

    assert response.ok is True
    assert chat.request is not None
    assert chat.request.metadata.tenant_id == "ACME"
    assert chat.request.metadata.user_id == "DEFAULT_USER"
    assert chat.request.metadata.retrieval_query == "Hello"
    assert chat.request.metadata.chunk_ids == ("chunk-1",)
    assert len(chat.request.messages) == 1
    assert "HarborRAG is a retrieval-augmented generation platform." in (
        chat.request.messages[0].content
    )
    assert chat.request.messages[0].content.endswith("Question: Hello")
    assert response.data["answer"] == answer
    assert response.data["usage"]["prompt_tokens"] == 4
    assert response.data["usage"]["completion_tokens"] == 2
    assert response.data["citations"] == [
        {
            "n": 1,
            "chunk_id": "chunk-1",
            "document_id": "doc-1",
            "title": "doc-1",
            "snippet": "HarborRAG is a retrieval-augmented generation platform.",
            "url": None,
            "page": None,
            "document_version_id": None,
            "document_kind": None,
            "section_path": [],
            "source_item_id": None,
        }
    ]
    assert set(response.data) == {
        "completion_id",
        "session_id",
        "trace_id",
        "mode",
        "answer",
        "citations",
        "usage",
    }


@pytest.mark.asyncio
async def test_both_model_calls_of_a_turn_carry_the_callers_key_id() -> None:
    """The scope check's call and the answer's call carry the key ID, never the key.

    Model telemetry keeps the key ID, so Langfuse can tell which key made each call.

    Kills: the key ID set on the scope check only, which leaves answer generations in
    Langfuse without a key.
    """
    chat = FakeChatFacade()
    runtime = FakeRuntime(chat, FakeRetrievalFacade(()))
    service = AppService(
        FakeComposition({"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: runtime,  # type: ignore[arg-type]
        ),
    )
    options = await _options(service)

    response = await service.chat_completion(
        "Hello", tenant_id="ACME", principal_id="reader-1", options=options
    )

    assert response.ok is True
    calls = [*chat.gate_requests, *chat.requests]
    assert [call.metadata.key_id for call in calls] == [str(READER_ACCESS.key_id)] * 2


@pytest.mark.asyncio
async def test_chat_completion_hides_provider_failure_details() -> None:
    """A provider failure reaches the caller without the provider's error text."""
    runtime = FakeRuntime(
        FakeChatFacade(ChatScript(failure=RuntimeError("secret provider response")))
    )
    service = AppService(
        FakeComposition({"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: runtime,  # type: ignore[arg-type]
        ),
    )
    options = await _options(service, tenant_id="DEFAULT")

    response = await service.chat_completion(
        "Hello",
        tenant_id="DEFAULT",
        principal_id="reader-1",
        options=options,
    )

    assert response.ok is False
    assert response.error == "RuntimeError"
    assert "secret provider response" not in str(response.data)


@pytest.mark.asyncio
async def test_chat_completion_defaults_to_vector_only_retrieval() -> None:
    """Chat completion requests vector-only retrieval by default."""
    retrieval = FakeRetrievalFacade()
    runtime = FakeRuntime(FakeChatFacade(), retrieval)
    service = AppService(
        FakeComposition({"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: runtime,  # type: ignore[arg-type]
        ),
    )
    options = await _options(service)

    await service.chat_completion(
        "Hello",
        tenant_id="ACME",
        principal_id="reader-1",
        options=options,
    )

    assert retrieval.request is not None
    assert retrieval.request.observe_graph is False


@pytest.mark.asyncio
async def test_chat_completion_recalls_at_most_three_exchanges() -> None:
    """The public contract always retains at most three complete exchanges."""
    chat = FakeChatFacade()
    runtime = FakeRuntime(chat)
    service = AppService(
        FakeComposition({"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: runtime,  # type: ignore[arg-type]
        ),
    )
    options = await _options(service)

    await service.chat_completion(
        "First question",
        tenant_id="ACME",
        principal_id="reader-1",
        options=options,
    )
    await service.chat_completion(
        "Second question",
        tenant_id="ACME",
        principal_id="reader-1",
        options=options,
    )
    await service.chat_completion(
        "Third question",
        tenant_id="ACME",
        principal_id="reader-1",
        options=options,
    )
    await service.chat_completion(
        "Fourth question",
        tenant_id="ACME",
        principal_id="reader-1",
        options=options,
    )

    fourth = chat.requests[3]
    assert replayed(fourth) == [
        "First question",
        "Hello",
        "Second question",
        "Hello",
        "Third question",
        "Hello",
        "Fourth question",
    ]
    assert fourth.metadata.user_id == "DEFAULT_USER"
    assert fourth.metadata.conversation_id == options.session_id
