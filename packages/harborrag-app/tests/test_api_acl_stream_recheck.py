"""An open event stream re-runs its key check and ends with one error frame once it fails.

The access service reuses a key's context for 50 ms here unless a test says otherwise, so
each stream re-checks its key every 50 ms. Each test revokes the key while its request is running, as an administrator
would, and names the mutant it kills.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from app_test_access import AccessFixture, FakeMonotonic, tenant_roles_corpus
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.base import utc_now
from harborrag_core.contracts.events import HarborEvent
from harborrag_core.models.chat import HarborChatRequest, HarborChatStreamChunk
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security.access_service import AccessService, AccessServiceOptions
from harborrag_runtime.testing.chat_fakes import ChatScript, FakeChatFacade, FakeRuntime

pytestmark = [pytest.mark.unit, pytest.mark.acl]

STREAM_KEY = "DEFAULT.admin"
UNAUTHENTICATED_FRAME = (
    "error",
    {"code": "unauthenticated", "message": "missing or invalid credentials"},
)


@pytest.fixture
def access(request: pytest.FixtureRequest) -> AccessFixture:
    """The tenant role keys, with a context reused for 50 ms unless a test sets another time."""
    store, keys = InMemoryAccessStore.from_corpus(tenant_roles_corpus(), environment="dev")
    monotonic = FakeMonotonic()
    cache_ttl = getattr(request, "param", timedelta(milliseconds=50))
    options = AccessServiceOptions(environment="dev", cache_ttl=cache_ttl)
    return AccessFixture(store, AccessService(store, options, monotonic=monotonic), keys, monotonic)


def _revoke(access: AccessFixture) -> None:
    """Revoke the stream's key and let its cached context expire."""
    access.store.revoke_key(STREAM_KEY, utc_now())
    access.monotonic.advance(1)


def _frames(body: str) -> list[tuple[str, dict[str, object]]]:
    frames = []
    for block in body.strip().split("\n\n"):
        lines = [line for line in block.splitlines() if not line.startswith(":")]
        if not lines:
            continue
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
        data = next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
        frames.append((event, json.loads(data)))
    return frames


def _client(service: MockAppService, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """A client of an app whose streams end at a 2 s deadline, so a missed check cannot hang."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    return TestClient(create_fastapi_app(ApiSettings(api_stream_timeout_seconds=2.0)))


def test_ingestion_stream_ends_with_one_error_frame_after_its_key_is_revoked(
    monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> None:
    """A run tailed past its key's revocation ends with one ``unauthenticated`` error frame.

    Kills the mutant: the stream checked only when it opens, so it keeps tailing the run
    for its whole deadline after the key is revoked.
    """

    class _RevokedWhileTailing(MockAppService):
        async def stream_ingestion_events(
            self, task_id: str, *, after_seq: int | None = None
        ) -> AsyncIterator[HarborEvent]:
            del task_id, after_seq
            yield HarborEvent(name="task.t1.run.status", trace_id="t1", payload={"n": 1}, seq=1)
            _revoke(access)
            await asyncio.Event().wait()

    with _client(_RevokedWhileTailing(), monkeypatch) as client:
        response = client.get("/v1/admin/ingestions/t1/events", headers=access.headers(STREAM_KEY))

    assert response.status_code == 200
    assert _frames(response.text) == [("run.status", {"n": 1}), UNAUTHENTICATED_FRAME]


def test_chat_stream_of_a_key_revoked_during_the_turn_ends_before_the_answer(
    monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> None:
    """An answer that starts after its key was revoked is not sent; one error frame is.

    The events sent while the key still held stay; no text and no ``run.completed`` follow.

    Kills the mutant: the chat stream sent without re-running the key check, so a revoked
    key still receives the answer it asked for.
    """

    answer = "Rollback takes two steps"

    class _RevokedWhileAnswering(FakeChatFacade):
        async def stream(
            self, request: HarborChatRequest, *, prompt: object | None = None
        ) -> AsyncIterator[HarborChatStreamChunk]:
            _revoke(access)
            await asyncio.sleep(0.06)
            async for chunk in super().stream(request, prompt=prompt):
                yield chunk

    service = MockAppService()
    service.use_runtime(
        FakeRuntime(_RevokedWhileAnswering(ChatScript(answer=answer)), service.retrieval)
    )

    with _client(service, monkeypatch) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"message": "What changed?", "mode": "instant", "stream": True},
            headers=access.headers(STREAM_KEY),
        )

    assert response.status_code == 200
    frames = _frames(response.text)
    assert [name for name, _ in frames] == ["run.started", "retrieval.results", "error"]
    assert frames[-1] == UNAUTHENTICATED_FRAME
    assert answer not in response.text
    assert "id: 3\nevent: error\n" in response.text


@pytest.mark.parametrize("access", [timedelta(seconds=60)], indirect=True)
def test_a_stream_opened_on_an_old_cached_key_check_ends_when_that_check_expires(
    monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> None:
    """A key revoked under a nearly expired cached context loses its stream as that expires.

    Kills the mutant: the next check timed a whole cache lifetime after the last one, which
    keeps a revoked key's stream open for up to two lifetimes.
    """

    class _RevokedWhileTailing(MockAppService):
        async def stream_ingestion_events(
            self, task_id: str, *, after_seq: int | None = None
        ) -> AsyncIterator[HarborEvent]:
            del task_id, after_seq
            _revoke(access)
            yield HarborEvent(name="task.t1.run.status", trace_id="t1", payload={"n": 1}, seq=1)
            await asyncio.Event().wait()

    with _client(_RevokedWhileTailing(), monkeypatch) as client:
        assert client.get("/v1/me", headers=access.headers(STREAM_KEY)).status_code == 200
        access.monotonic.advance(59.95)
        response = client.get("/v1/admin/ingestions/t1/events", headers=access.headers(STREAM_KEY))

    assert _frames(response.text)[-1] == UNAUTHENTICATED_FRAME
