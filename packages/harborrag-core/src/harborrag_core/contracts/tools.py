"""Contracts of a service-level MCP tool and the identity it is invoked under."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

from harborrag_core.security import AccessContext
from harborrag_core.security.grants import CallerAccess

MAX_TOOL_RESULTS = 20


@dataclass(frozen=True, slots=True)
class ToolBehavior:
    """Behaviour hints a tool advertises to clients.

    Attributes:
        read_only: The tool changes nothing.
        destructive: The tool may delete or overwrite data.
        idempotent: Repeating a call has no further effect.
        open_world: The tool reaches systems outside HarborRAG.
    """

    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Name, schemas and behaviour of one tool.

    Attributes:
        name: Tool name clients call.
        description: Text a client model reads when choosing the tool.
        input_schema: JSON schema of the arguments.
        capability: Capability the tool needs.
        output_schema: JSON schema of the result, if declared.
        annotations: Protocol annotations from third-party specs; built-in reader tools use
            ``behavior`` instead.
        behavior: Behaviour hints of the tool.
    """

    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object"})
    capability: Literal["read", "write", "ingestion", "admin"] = "read"
    output_schema: dict[str, Any] | None = None
    annotations: dict[str, Any] | None = None
    behavior: ToolBehavior | None = None


class BaseTool(ABC):
    """Contract for a service-level tool served over MCP."""

    spec: ToolSpec

    @abstractmethod
    async def call(
        self,
        arguments: dict[str, object],
        *,
        principal_id: str,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Run the tool for ``principal_id`` and return its result."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class ToolInvocationContext:
    """Identity established by the caller's trusted transport or runtime.

    Attributes:
        access: Tenant scope the call runs under.
        invocation_id: Transport's identifier for this call, if any.
        caller: The verified key holder behind the call, or ``None`` when no key was resolved.
    """

    access: AccessContext
    invocation_id: str | None = None
    caller: CallerAccess | None = None
