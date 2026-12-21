"""The contract every HarborRAG MCP server keeps: list tools, and run one for its caller."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from harborrag_core.contracts.tools import ToolInvocationContext, ToolSpec

if TYPE_CHECKING:
    from harborrag_core.security.grants import CallerAccess


class BaseMcpServer(ABC):
    """Contract for an MCP server exposing only audited service-level tools."""

    @abstractmethod
    def list_tools(self, tenant_id: str | None = None) -> list[ToolSpec]:
        """List the specs of the tools enabled for ``tenant_id``, or globally for None."""
        raise NotImplementedError

    @abstractmethod
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object] | None = None,
        *,
        caller: CallerAccess | None = None,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Run one tool for ``caller``, or under a trusted in-process ``context``."""
        raise NotImplementedError


def tool_reported_error(result: dict[str, object]) -> bool:
    """Whether a tool's own payload says the call failed.

    One predicate for both readers. The audit treated ``status == "error"`` as
    a failure while the MCP handler raised only on ``ok is False``, so the two
    could disagree about the same result -- a call recorded as failed and
    returned as successful.
    """
    return result.get("ok") is False or result.get("status") == "error"
