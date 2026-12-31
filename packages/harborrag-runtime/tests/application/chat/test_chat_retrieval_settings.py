"""Chat reads ``retrieval.top_k`` and ``retrieval.rerank`` of the session's project on every turn."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.domain.project import Project
from harborrag_runtime.application.chat import ChatApplicationService, ChatExecutionOptions
from harborrag_runtime.application.schemas import AppResponse
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import ConversationIdentity
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.testing.chat_fakes import (
    ChatScript,
    FakeChatFacade,
    FakeConfigProvider,
    FakeRetrievalFacade,
    FakeRuntime,
    tenant_reader,
)
from harborrag_runtime.testing.chat_service_double import FakeConnectionCatalog

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""


class FakeProjects:
    """Project repository stand-in that returns an ACME project for any ID."""

    async def get(self, project_id: str, *, tenant_ids: frozenset[str] | None) -> Project:
        """Return an ACME project named after the requested ID."""
        return Project(id=project_id, name=project_id, collection="c", tenant_id="ACME")


async def _complete(
    provider: FakeConfigProvider, *, project_id: str | None, env_top_k: int = 5
) -> tuple[AppResponse, FakeRetrievalFacade]:
    memory = InMemoryConversationMemory()
    await memory.create(
        ConversationIdentity("ACME", "reader-1", "session-1", "reader-1"), project_id=project_id
    )
    catalog = FakeConnectionCatalog()
    catalog.add("demo", "demo/docs", ("scope-docs",), source_id="src_docs", documents=1)
    retrieval = FakeRetrievalFacade()
    runtime = FakeRuntime(FakeChatFacade(ChatScript(answer="Hello")), retrieval)
    service = ChatApplicationService(
        lambda: runtime,  # type: ignore[arg-type]
        RuntimeSettings(chat_retrieval_top_k=env_top_k),
        memory=memory,
        projects=FakeProjects(),  # type: ignore[arg-type]
        config=provider,  # type: ignore[arg-type]
        catalog=catalog,
    )
    response = await service.complete(
        "Hello",
        tenant_id="ACME",
        principal_id="reader-1",
        options=ChatExecutionOptions(
            access=READER_ACCESS, session_id="session-1", user_id="reader-1"
        ),
    )
    return response, retrieval


async def _search_top_k(
    provider: FakeConfigProvider, *, project_id: str | None, env_top_k: int = 5
) -> int:
    _, retrieval = await _complete(provider, project_id=project_id, env_top_k=env_top_k)
    return retrieval.request.top_k  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_chat_uses_project_top_k() -> None:
    """Chat retrieval uses the project's top-k over the tenant's."""
    provider = FakeConfigProvider({"project:demo": 7, "tenant": 3})

    assert await _search_top_k(provider, project_id="demo") == 7


@pytest.mark.asyncio
async def test_chat_uses_tenant_top_k_without_a_project() -> None:
    """Without a project, chat retrieval uses the tenant's top-k."""
    assert await _search_top_k(FakeConfigProvider({"tenant": 3}), project_id=None) == 3


@pytest.mark.asyncio
async def test_chat_default_keeps_env_top_k() -> None:
    """With no override, chat retrieval keeps the environment top-k."""
    assert await _search_top_k(FakeConfigProvider(), project_id="demo", env_top_k=9) == 9


@pytest.mark.asyncio
async def test_chat_reranks_when_the_project_turns_it_on() -> None:
    """Chat retrieval reranks when the project enables it."""
    provider = FakeConfigProvider(rerank={"project:demo": True, "tenant": False})

    _, retrieval = await _complete(provider, project_id="demo")

    assert retrieval.request.rerank is True  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_chat_does_not_rerank_by_default() -> None:
    """Chat retrieval does not rerank when nothing enables it."""
    _, retrieval = await _complete(FakeConfigProvider(), project_id="demo")

    assert retrieval.request.rerank is False  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_chat_without_a_provider_keeps_env_top_k() -> None:
    """Without a config provider, chat retrieval keeps the environment top-k."""
    memory = InMemoryConversationMemory()
    await memory.create(ConversationIdentity("ACME", "reader-1", "session-1", "reader-1"))
    retrieval = FakeRetrievalFacade()
    runtime = FakeRuntime(FakeChatFacade(ChatScript(answer="Hello")), retrieval)
    service = ChatApplicationService(
        lambda: runtime,  # type: ignore[arg-type]
        RuntimeSettings(chat_retrieval_top_k=9),
        memory=memory,
    )

    await service.complete(
        "Hello",
        tenant_id="ACME",
        principal_id="reader-1",
        options=ChatExecutionOptions(
            access=READER_ACCESS, session_id="session-1", user_id="reader-1"
        ),
    )

    assert retrieval.request.top_k == 9  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_chat_surfaces_an_unavailable_provider() -> None:
    """An unavailable config provider raises the unavailable error instead of falling back."""
    provider = FakeConfigProvider()
    provider.unavailable = True

    with pytest.raises(HarborUnavailableError):
        await _complete(provider, project_id=None)
