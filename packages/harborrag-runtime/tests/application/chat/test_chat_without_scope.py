"""A chat search for a caller without a scope finds nothing and raises nothing.

The retrieval facade and service are the real ones over the engine's retrieval fakes.
"""

from __future__ import annotations

import pytest

from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.context import AccessContext
from harborrag_engine.chat.scope import RetrievalScope
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import CanonicalTopology, TopologyVectors, service
from harborrag_runtime.application.chat.retrieval import search_documents
from harborrag_runtime.memory import MemoryContext
from harborrag_runtime.retrieval.facades import RetrievalFacade
from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRuntime

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("tenant-1")


class _Owner:
    """The owner the retrieval facade opens its retrieval service through.

    Args:
        service: The retrieval service the facade searches.
    """

    def __init__(self, service: RuntimeRetrievalService) -> None:
        self._service = service

    async def _retrieval_service(self) -> RuntimeRetrievalService:
        """Return the retrieval service."""
        return self._service


@pytest.mark.asyncio
async def test_retrieve_without_scope_returns_empty_not_error() -> None:
    """A turn's search for a caller whose access has no scope returns no passages.

    The store accepts no read, and none is refused.

    Mutant killed: the missing-scope short-circuit removed from ``retrieve``, so the vector
    store refuses the scope-less read and the turn fails instead of finding nothing.
    """
    vectors = TopologyVectors()
    runtime = FakeRuntime(
        FakeChatFacade(), RetrievalFacade(_Owner(service(CanonicalTopology(), vectors)))
    )

    response = await search_documents(
        runtime,  # type: ignore[arg-type]  # the chat test runtime, not the full SDK
        MemoryContext(messages=(), standalone_query="q"),
        scope=RetrievalScope(access=AccessContext(principal_id="user:usr_x", tenant_id=TENANT)),
        top_k=5,
        rerank=False,
    )

    assert response.results == ()
    assert vectors.accesses == []
