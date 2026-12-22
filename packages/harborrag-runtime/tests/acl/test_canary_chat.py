"""A chat prompt and its citations hold only passages the caller may read.

The production chat service answers over the canary search world: the real retrieval engine
over a real Qdrant, embedded or a server, loaded with the canary corpus, and the final check
against the in-memory permission store. Only the chat model is a double. Every absence check
is paired with a check that the key's own canaries are there.
"""

from __future__ import annotations

import pytest

from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_A, canary_document_id
from harborrag_runtime.application.chat import ChatClientMixin, ChatExecutionOptions
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.testing.acl_world import (
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_connection_catalog,
)
from harborrag_runtime.testing.chat_fakes import ChatScript, FakeChatFacade
from harborrag_runtime.testing.chat_service_double import ChatServiceFixture

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

SETTINGS = RuntimeSettings(chat_retrieval_top_k=50, chat_retrieval_min_relevance=0)
"""Keeps every passage retrieval returns, so an empty prompt cannot pass an absence check."""


class _ChatOverWorld(ChatServiceFixture, ChatClientMixin):
    """The production chat service answering through the canary world's retrieval."""

    def __init__(self, world: CanarySearchWorld, chat: FakeChatFacade) -> None:
        self.conversations = InMemoryConversationMemory()
        self.known_projects = set()
        self.tenant_projects = {}
        self._compose_chat()
        self.chat_runtime = world.runtime(chat)
        self.catalog = canary_connection_catalog()
        self.use_chat_settings(SETTINGS)


def _documents_of(*source_keys: str) -> set[str]:
    return {
        str(canary_document_id(document))
        for document in CANARY_CORPUS.documents
        if document.source_key in source_keys
    }


async def test_chat_prompt_and_citations_hold_only_checked_passages(
    world: CanarySearchWorld,
) -> None:
    """The model sees and cites only ``eng.user``'s passages, and sees both of its canaries.

    Kills the mutants: chat retrieving with a whole-tenant scope (a ``never_find`` canary
    reaches the prompt), and a filter that refuses everything (the key's own canaries are
    missing).
    """
    chat = FakeChatFacade(ChatScript(answer="[1] [2] [3]"))
    app = _ChatOverWorld(world, chat)
    caller = await world.caller("eng.user")
    expected = next(item for item in CANARY_CORPUS.expected if item.key_name == "eng.user")

    response = await app.chat_completion(
        "CANARY-EMPLOYEES CANARY-TECH CANARY-ARCH",
        tenant_id=TENANT_A,
        principal_id=caller.caller.principal_id,
        options=ChatExecutionOptions(access=caller, mode="instant"),
    )

    evidence = str(chat.requests[-1].messages[-1].content).rsplit("\n\nQuestion: ", 1)[0]
    assert {token for token in expected.never_find if token in evidence} == set()
    assert STALE_EMPLOYEES_TOKEN not in evidence
    assert "CANARY-TECH" in evidence
    assert "CANARY-ARCH" in evidence
    citations = response.data["citations"]
    assert len(citations) == 3
    assert {citation["document_id"] for citation in citations} <= _documents_of("tech", "arch")
    assert world.drops != []
