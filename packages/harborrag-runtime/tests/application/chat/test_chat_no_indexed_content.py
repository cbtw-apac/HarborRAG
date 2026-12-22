"""A tenant that has not ingested gets an actionable answer, not a 503.

``prepare_turn`` runs inside ``complete``'s ``except Exception``, so anything
retrieval raises became "the chat service is unavailable". For a missing
index that is wrong twice over: the service is healthy, and the caller's fix
is to ingest rather than to retry.
"""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborNoIndexedContentError
from harborrag_runtime.application.chat import ChatApplicationService, ChatExecutionOptions
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import ConversationIdentity
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.testing.chat_fakes import (
    FakeChatFacade,
    FakeRetrievalFacade,
    FakeRuntime,
    tenant_reader,
)

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""

IDENTITY = ConversationIdentity("ACME", "reader-1", "session-1", "reader-1")


class _NoIndexRetrieval(FakeRetrievalFacade):
    async def search(self, request: object) -> object:
        del request
        raise HarborNoIndexedContentError(
            "No content has been ingested yet, so there is nothing to search"
        )


async def _service() -> ChatApplicationService:
    memory = InMemoryConversationMemory()
    await memory.create(IDENTITY)
    runtime = FakeRuntime(FakeChatFacade(), _NoIndexRetrieval())  # type: ignore[arg-type]
    return ChatApplicationService(lambda: runtime, RuntimeSettings(), memory=memory)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_completion_propagates_no_indexed_content_instead_of_failing() -> None:
    """It must reach the transport as itself, so the transport can send 409."""
    service = await _service()

    with pytest.raises(HarborNoIndexedContentError):
        await service.complete(
            "Hello",
            tenant_id="ACME",
            principal_id="reader-1",
            options=ChatExecutionOptions(
                access=READER_ACCESS, session_id="session-1", user_id="reader-1"
            ),
        )
