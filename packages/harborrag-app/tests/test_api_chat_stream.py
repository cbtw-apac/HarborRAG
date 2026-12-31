"""``stream: true``: a fresh turn's events relayed live as the Story 5 event sequence.

``retrieval.results`` is a preview sent right after retrieval finds passages, numbered by
retrieval rank, before ``message.delta``. ``citation`` waits for the answer's citations to
be numbered by actual citation order, which only happens once the whole answer exists, so
it and ``run.completed`` close the sequence.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from dataclasses import replace

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations import LocalOperations, Scope
from harborrag_app.operations.principal import Principal
from harborrag_app.operations.schemas.chat import ChatCompletionRequest, ChatSessionCreateRequest
from harborrag_core.models.chat import HarborChatRequest, HarborChatStreamChunk
from harborrag_core.models.chat.enums import StreamEventType
from harborrag_runtime.testing.chat_fakes import tenant_reader

pytestmark = pytest.mark.unit


@pytest.fixture
def service() -> MockAppService:
    """A mock app service with no seeded projects."""
    return MockAppService()


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, service: MockAppService, access: AccessFixture
) -> Iterator[TestClient]:
    """A test client of the app, signed in as the default tenant's admin."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app, headers=access.headers("DEFAULT.admin")) as test_client:
        yield test_client


def _sse_frames(body: str) -> list[tuple[str, dict[str, object]]]:
    frames = []
    for block in body.strip().split("\n\n"):
        lines = block.splitlines()
        if block.startswith(":"):
            continue
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
        data = next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
        frames.append((event, json.loads(data)))
    return frames


def _sse_ids(body: str) -> list[int]:
    ids = []
    for block in body.strip().split("\n\n"):
        lines = block.splitlines()
        if block.startswith(":"):
            continue
        ids.append(
            int(next(line.removeprefix("id: ") for line in lines if line.startswith("id: ")))
        )
    return ids


def _session(client: TestClient, tenant: str = "DEFAULT") -> str:
    response = client.post("/v1/chat/sessions", json={}, headers={"X-Tenant-Id": tenant})
    assert response.status_code == 201
    return response.json()["session_id"]


def test_a_stream_sends_the_answer_then_the_completion_stored_in_history(
    client: TestClient,
) -> None:
    """Verify event order, IDs and equality with the stored exchange."""
    session_id = _session(client)

    response = client.post(
        "/v1/chat/completions",
        json={"session_id": session_id, "message": "Explain HarborRAG", "stream": True},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(response.text)
    completion = frames[-1][1]
    assert [name for name, _ in frames] == [
        "run.started",
        "retrieval.results",
        "message.delta",
        *(["citation"] * len(completion["citations"])),
        "usage",
        "run.completed",
    ]
    assert frames[0][1] == {"session_id": session_id, "mode": "classic", "replayed": False}
    assert "citations" in frames[1][1]
    assert frames[2][1] == {"content": completion["answer"]}
    assert [frame[1] for frame in frames[3:-2]] == completion["citations"]
    assert frames[-2] == ("usage", completion["usage"])
    ids = _sse_ids(response.text)
    assert ids == list(range(1, len(frames) + 1))
    joined = "".join(frame[1]["content"] for frame in frames if frame[0] == "message.delta")
    newest = client.get(f"/v1/chat/sessions/{session_id}/messages").json()["items"][0]
    assert newest["message_id"] == completion["completion_id"]
    assert joined == newest["content"] == completion["answer"]
    assert newest["citations"] == completion["citations"]
    assert newest["trace_id"] == completion["trace_id"]


def test_a_stream_refuses_an_empty_message_before_it_opens(client: TestClient) -> None:
    """An empty message with stream on is refused with a JSON 422 before any stream opens."""
    response = client.post("/v1/chat/completions", json={"message": "", "stream": True})

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/json")


def test_a_history_write_failure_after_the_answer_ends_with_one_error_frame(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure after the first frame ends the stream, and the log names its cause once."""
    session_id = _session(client)

    async def _fails_to_store(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the store is down")

    monkeypatch.setattr(
        "harborrag_runtime.application.chat.service.record_exchange", _fails_to_store
    )

    with caplog.at_level(logging.WARNING, logger="harborrag.app"):
        response = client.post(
            "/v1/chat/completions",
            json={"session_id": session_id, "message": "Explain HarborRAG", "stream": True},
        )

    assert response.status_code == 200
    frames = _sse_frames(response.text)
    names = [name for name, _ in frames]
    assert "message.delta" in names
    assert "run.completed" not in names
    assert names[-1] == "error"
    assert frames[-1][1]["code"] == "dependency_unavailable"
    assert _sse_ids(response.text) == list(range(1, len(frames) + 1))
    [record] = [entry for entry in caplog.records if entry.name.startswith("harborrag.app")]
    assert getattr(record, "event", None) == "api.stream_failed"
    assert record.levelno == logging.ERROR
    assert "RuntimeError" in record.getMessage()
    assert "the store is down" not in record.getMessage()


def test_a_stalled_answer_ends_the_stream_at_its_deadline(
    monkeypatch: pytest.MonkeyPatch, service: MockAppService, access: AccessFixture
) -> None:
    """A model that never finishes must not ping forever or hold its capacity slot."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))

    async def _stalls_after_the_first_piece(
        request: HarborChatRequest, *, prompt: object | None = None
    ) -> AsyncIterator[HarborChatStreamChunk]:
        del request, prompt
        yield HarborChatStreamChunk(
            event=StreamEventType.TEXT_DELTA,
            logical_model="primary",
            provider="mock",
            provider_model="mock-chat",
            deployment="internal-deployment",
            text_delta=service.chat.answer,
        )
        await asyncio.Event().wait()

    monkeypatch.setattr(service.chat, "stream", _stalls_after_the_first_piece)
    settings = ApiSettings.model_construct(
        api_stream_timeout_seconds=0.05, chat_stream_heartbeat_seconds=1.0
    )

    headers = access.headers("DEFAULT.admin")
    with TestClient(create_fastapi_app(settings), headers=headers) as test_client:
        response = test_client.post(
            "/v1/chat/completions", json={"message": "Explain HarborRAG", "stream": True}
        )

    assert response.status_code == 200
    frames = _sse_frames(response.text)
    assert frames[-1][0] == "error"
    assert frames[-1][1]["code"] == "deadline_exceeded"
    assert _sse_ids(response.text) == list(range(1, len(frames) + 1))


def test_stalled_first_token_gets_pings_and_a_deadline(
    monkeypatch: pytest.MonkeyPatch, service: MockAppService, access: AccessFixture
) -> None:
    """Keep the connection alive and release the session after a first-token timeout."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    service.chat.hold = asyncio.Event()
    settings = ApiSettings.model_construct(
        api_request_timeout_seconds=2.0,
        api_stream_timeout_seconds=0.2,
        chat_stream_heartbeat_seconds=0.02,
    )
    headers = access.headers("DEFAULT.admin")
    with TestClient(create_fastapi_app(settings), headers=headers) as client:
        session_id = _session(client)
        body = {"session_id": session_id, "message": "Explain HarborRAG", "stream": True}
        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code == 200
        assert ": ping\n\n" in response.text
        frames = _sse_frames(response.text)
        assert [name for name, _ in frames] == ["run.started", "retrieval.results", "error"]
        assert frames[-1][1]["code"] == "deadline_exceeded"
        assert _sse_ids(response.text) == [1, 2, 3]
        service.chat.hold = None
        retry = client.post("/v1/chat/completions", json=body)
        assert _sse_frames(retry.text)[-1][0] == "run.completed"


def test_restricted_stream_excludes_foreign_and_unscoped_evidence(
    client: TestClient, service: MockAppService
) -> None:
    """Check the prompt, preview, final answer and history against the same scope."""
    service.known_projects = {"demo"}
    service.catalog.add("demo", "demo/one", ("allowed",), source_id="src_one", documents=1)
    hit = service.retrieval.results[0]
    service.retrieval.results = (
        replace(
            hit, id="foreign", text="private foreign text", metadata={"source_scope_id": "other"}
        ),
        replace(hit, id="missing", text="unverified text", metadata={}),
        replace(hit, metadata={**hit.metadata, "source_scope_id": "allowed"}),
    )
    session = client.post("/v1/chat/sessions", json={"project_id": "demo"}).json()["session_id"]
    response = client.post(
        "/v1/chat/completions",
        json={
            "message": "Explain HarborRAG",
            "session_id": session,
            "stream": True,
        },
    )
    frames = _sse_frames(response.text)
    assert [item["chunk_id"] for item in frames[1][1]["citations"]] == [hit.id]
    history = client.get(f"/v1/chat/sessions/{session}/messages").text
    for output in (response.text, service.chat.requests[-1].model_dump_json(), history):
        assert hit.text in output
        assert "private foreign text" not in output
        assert "unverified text" not in output


def test_json_works_without_model_streaming(
    client: TestClient, service: MockAppService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise a deployment that supports ordinary completions only."""

    def unsupported(*args: object, **kwargs: object) -> None:
        raise AssertionError("This deployment cannot stream")

    monkeypatch.setattr(service.chat, "stream", unsupported)
    response = client.post("/v1/chat/completions", json={"message": "Hello", "stream": False})
    assert response.status_code == 200
    assert response.json()["answer"]
    assert len(service.chat.requests) == 1


@pytest.mark.parametrize("mode", ["instant", "classic"])
def test_unreported_answer_usage_has_unknown_cost(
    client: TestClient, service: MockAppService, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Keep the cost unknown even when the scope check has a known price."""
    service.chat.cost = 0.01
    original = service.chat.stream

    async def without_usage(
        request: HarborChatRequest, *, prompt: object = None
    ) -> AsyncIterator[HarborChatStreamChunk]:
        async for chunk in original(request, prompt=prompt):
            yield chunk.model_copy(update={"usage": None, "estimated_cost_usd": None})

    monkeypatch.setattr(service.chat, "stream", without_usage)
    response = client.post(
        "/v1/chat/completions", json={"message": "Hello", "stream": True, "mode": mode}
    )
    frames = _sse_frames(response.text)
    assert frames[-2][0] == "usage"
    assert frames[-2][1]["cost_usd"] is None


def test_usage_survives_a_final_chunk_without_accounting(
    client: TestClient, service: MockAppService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the last reported usage and cost across separate provider events."""
    service.chat.cost = 0.012
    original = service.chat.stream

    async def with_trailer(
        request: HarborChatRequest, *, prompt: object = None
    ) -> AsyncIterator[HarborChatStreamChunk]:
        async for chunk in original(request, prompt=prompt):
            if chunk.event == StreamEventType.COMPLETED:
                yield chunk.model_copy(update={"event": StreamEventType.USAGE})
                yield chunk.model_copy(update={"usage": None, "estimated_cost_usd": None})
            else:
                yield chunk

    monkeypatch.setattr(service.chat, "stream", with_trailer)
    response = client.post(
        "/v1/chat/completions", json={"message": "Hello", "stream": True, "mode": "instant"}
    )
    usage = _sse_frames(response.text)[-2][1]
    assert usage["cost_usd"] == 0.012
    assert usage["prompt_tokens"] == 2
    assert usage["completion_tokens"] == 1


@pytest.mark.asyncio
async def test_disconnect_after_start_releases_unspent_key_and_session(
    service: MockAppService,
) -> None:
    """Let a client retry when it disconnected before either model call."""
    operations = LocalOperations(service)
    scope = Scope(Principal("reader", "reader", frozenset({"acme"})), "acme", tenant_reader("acme"))
    session = await operations.create_chat_session(scope, ChatSessionCreateRequest())
    request = ChatCompletionRequest(message="Explain", session_id=session.session_id, stream=True)
    first = await operations.create_chat_completion(
        scope, request, idempotency_key="disconnect", trace_id="1" * 32
    )
    assert isinstance(first.events, AsyncGenerator)
    assert b"event: run.started" in await anext(first.events)
    await first.events.aclose()
    assert not service.chat.gate_requests
    assert not service.chat.requests

    retry = await operations.create_chat_completion(
        scope, request, idempotency_key="disconnect", trace_id="2" * 32
    )
    assert retry.events is not None
    frames = [frame async for frame in retry.events]
    assert b"event: run.completed" in frames[-1]
    assert len(service.chat.requests) == 1
