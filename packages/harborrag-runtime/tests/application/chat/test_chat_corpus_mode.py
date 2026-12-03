"""RAG chat reads the shared corpus on the same basis as MCP retrieval.

Ingestion writes no ACL snapshot rows, so a tenant ingested under
``tenant_shared`` that chat searched as ``source_acl`` came back empty: every
hit was filtered out by an allow-list nothing ever populated.
"""

from __future__ import annotations

import pytest

from harborrag_runtime.application.chat import ChatApplicationService, ChatExecutionOptions
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import ConversationIdentity
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRetrievalFacade, FakeRuntime

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shared_tenant_id", "tenant_id", "expected"),
    [
        ("SHARED", "SHARED", "tenant_shared"),
        ("SHARED", "OTHER", "source_acl"),
        ("*", "SHARED", "tenant_shared"),
        ("*", "OTHER", "tenant_shared"),
    ],
)
async def test_only_the_shared_tenant_searches_on_the_shared_basis(
    shared_tenant_id: str, tenant_id: str, expected: str
) -> None:
    memory = InMemoryConversationMemory()
    await memory.create(ConversationIdentity(tenant_id, "reader-1", "session-1", "reader-1"))
    retrieval = FakeRetrievalFacade()
    service = ChatApplicationService(
        lambda: FakeRuntime(FakeChatFacade(answer="ok"), retrieval),  # type: ignore[arg-type]
        RuntimeSettings(
            corpus_access_mode="tenant_shared",
            corpus_shared_tenant_id=shared_tenant_id,
        ),
        memory=memory,
    )

    await service.complete(
        "What does the release policy say?",
        tenant_id=tenant_id,
        principal_id="reader-1",
        options=ChatExecutionOptions(session_id="session-1", user_id="reader-1"),
    )

    assert retrieval.request.access.corpus_mode == expected
