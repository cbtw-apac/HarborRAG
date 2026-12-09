"""Transport-independent authorization and validation around reader tools."""

from dataclasses import dataclass

import pytest

from harborrag_core.contracts.reader import RetrievalLane, RetrievalRequest, RetrievalResponse
from harborrag_core.contracts.tools import BaseTool, ToolInvocationContext, ToolSpec
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.security import AccessContext
from harborrag_engine.tools.budgets import ToolBudget
from harborrag_engine.tools.context import current_invocation
from harborrag_engine.tools.dispatcher import ToolInvoker
from harborrag_engine.tools.vector_search import VectorSearchTool

pytestmark = pytest.mark.unit

EMPTY_DIAGNOSTICS = {
    "candidate_hits": 0,
    "stale_candidates": 0,
    "unpublished_candidates": 0,
    "malformed_candidates": 0,
    "search_window": 0,
    "graph_nodes": 0,
    "graph_relations": 0,
    "graph_truncated": False,
    "duration_ms": 0.0,
    "graph_documents": [],
}


@dataclass
class EchoTool(BaseTool):
    """A tenant-scoped tool that answers ``{"ok": True}`` for the reader principal.

    Attributes:
        spec: The tool's name and schemas.
    """

    spec = ToolSpec(
        "echo_reader",
        "Echo a tenant-scoped reader request.",
        {
            "type": "object",
            "required": ["tenant_id"],
            "properties": {"tenant_id": {"type": "string"}},
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"const": True}},
            "additionalProperties": False,
        },
    )

    async def call(self, arguments: dict[str, object], *, principal_id: str) -> dict[str, object]:
        """Answer ``{"ok": True}`` for the reader principal."""
        assert principal_id == "reader"
        return {"ok": True}


@pytest.mark.acl
@pytest.mark.asyncio
async def test_invoker_refuses_a_mismatched_tenant_as_an_invariant_and_a_disabled_tool() -> None:
    """A tenant argument other than the context's raises ``HarborInvariantError``.

    The MCP registry always sets the argument to the context's tenant, so only a caller
    that skips that step reaches this check, and it is never a refusal a client sees.

    Kills: the tenant comparison dropped from ``ToolInvoker.invoke``, which lets a caller
    that skips the registry bind cursors and references to a tenant it does not read, and
    the mismatch raised as a client-visible ``PermissionError``.
    """
    invoker = ToolInvoker([EchoTool()])
    context = ToolInvocationContext(AccessContext(principal_id="reader", tenant_id="acme"))
    assert await invoker.invoke("echo_reader", {"tenant_id": "acme"}, context=context) == {
        "ok": True
    }
    with pytest.raises(HarborInvariantError):
        await invoker.invoke("echo_reader", {"tenant_id": "other"}, context=context)
    with pytest.raises(PermissionError):
        await invoker.invoke("echo_reader", {"tenant_id": "acme"}, context=context, enabled=False)


@pytest.mark.asyncio
async def test_execution_audit_records_rejected_and_completed_calls() -> None:
    """The execution audit records a completed call and a refused one."""

    class Audit:
        def __init__(self) -> None:
            self.outcomes: list[str] = []

        async def record(self, context: ToolInvocationContext, name: str, outcome: str) -> None:
            self.outcomes.append(outcome)

    audit = Audit()
    invoker = ToolInvoker([EchoTool()], audit=audit)
    context = ToolInvocationContext(AccessContext(principal_id="reader", tenant_id="acme"))

    await invoker.invoke("echo_reader", {"tenant_id": "acme"}, context=context)
    with pytest.raises(PermissionError):
        await invoker.invoke("echo_reader", {"tenant_id": "acme"}, context=context, enabled=False)
    assert audit.outcomes == ["success", "error"]


@pytest.mark.asyncio
async def test_caller_budget_cannot_widen_shared_limits() -> None:
    """A caller's budget can narrow the shared limits but never widen them."""
    invoker = ToolInvoker([EchoTool()], budget=ToolBudget(max_argument_bytes=10))
    context = ToolInvocationContext(AccessContext(principal_id="reader", tenant_id="acme"))

    with pytest.raises(ValueError, match="argument budget exceeded"):
        await invoker.invoke(
            "echo_reader",
            {"tenant_id": "acme"},
            context=context,
            budget=ToolBudget(label="Reader", max_argument_bytes=1000),
        )


@pytest.mark.asyncio
async def test_vector_tool_runs_with_only_a_retrieval_reader() -> None:
    """``vector_search`` runs with only a retrieval reader, and checks its principal."""

    class Reader:
        async def search(self, request: object) -> RetrievalResponse:
            return RetrievalResponse("search-1", RetrievalLane.HYBRID, (), {})

    tool = VectorSearchTool(reader=Reader())
    assert tool.runtime is None
    result = await tool.call({"tenant_id": "acme", "query": "policy"}, principal_id="reader")
    assert result["ok"] is True
    assert result["results"] == []
    context = ToolInvocationContext(AccessContext(principal_id="reader", tenant_id="acme"))
    with pytest.raises(PermissionError, match="principal"):
        await tool.call(
            {"tenant_id": "acme", "query": "policy"},
            principal_id="other",
            context=context,
        )


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_tool_reads_under_the_invocation_context_not_its_tenant_argument() -> None:
    """Inside an invocation, a retrieval tool searches with the context's access as it is.

    The tool runs under the invocation directly, because the invoker refuses a tenant
    argument that differs from the context before any tool runs.

    Kills: a run-time tenant comparison left in ``retrieval_inputs.access``, which fails the
    call when the argument and the context name different tenants, and a context rebuilt
    from the tenant argument.
    """
    requests: list[RetrievalRequest] = []

    class Reader:
        async def search(self, request: RetrievalRequest) -> RetrievalResponse:
            requests.append(request)
            return RetrievalResponse("search-1", RetrievalLane.HYBRID, (), dict(EMPTY_DIAGNOSTICS))

    tool = VectorSearchTool(reader=Reader())
    context = ToolInvocationContext(AccessContext(principal_id="reader", tenant_id="acme"))

    token = current_invocation.set(context)
    try:
        result = await tool.call(
            {"tenant_id": "other", "query": "policy"}, principal_id="reader", context=context
        )
    finally:
        current_invocation.reset(token)

    assert result["ok"] is True
    assert [request.access for request in requests] == [context.access]
