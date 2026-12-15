"""MCP ``vector_search`` for a caller without a scope succeeds with no passages.

The tool runs over the real retrieval facade and service, with the engine's retrieval fakes.
"""

from __future__ import annotations

import pytest

from harborrag_core.contracts.tools import ToolInvocationContext
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.context import AccessContext
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import CanonicalTopology, TopologyVectors, service
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.server import McpServer
from harborrag_runtime.retrieval.facades import RetrievalFacade
from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRuntime

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
PRINCIPAL = "user:usr_x"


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
    """``vector_search`` for a caller whose access has no scope answers ok with no passages.

    The caller's context is passed explicitly, so this holds before and after MCP builds
    the caller from its key.

    Mutant killed: the missing-scope short-circuit removed from ``retrieve``, so the vector
    store refuses the scope-less read and the tool reports a failure.
    """
    runtime = FakeRuntime(
        FakeChatFacade(),
        RetrievalFacade(_Owner(service(CanonicalTopology(), TopologyVectors()))),
    )
    server = McpServer(tools=[VectorSearchTool(runtime=runtime)], audit=McpAuditLog())  # type: ignore[arg-type]  # the chat test runtime has the one facade the tool reads

    result = await server.call_tool(
        "vector_search",
        {"query": "q", "tenant_id": TENANT},
        principal_id=PRINCIPAL,
        context=ToolInvocationContext(
            access=AccessContext(principal_id=PRINCIPAL, tenant_id=TenantId(TENANT))
        ),
    )

    assert result["ok"] is True
    assert result["results"] == []
