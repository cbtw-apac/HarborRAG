"""Checked tool execution for MCP.

The invoker trusts the context it is given: the caller's tenant and scope were settled
before it runs, so it checks enablement, budgets and schemas, never identity. A tenant
argument that disagrees with the context is a programming error, never a client refusal.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from dataclasses import dataclass, field

from harborrag_core.contracts.tools import BaseTool, ToolInvocationContext, ToolSpec
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.ports.tools import ToolAccessPolicy, ToolExecutionAudit

from .budgets import ToolBudget, result_count
from .context import current_invocation

_TENANT_ARGUMENT = "tenant_id"


@dataclass(slots=True)
class ToolInvoker:
    """Run catalog tools under budgets, schemas, an access policy and an execution audit.

    Attributes:
        tools: The catalog the invoker runs.
        budget: The shared limits; a caller's budget can only narrow them.
        audit: Records each call's outcome, when set.
        access_policy: Refuses a tool for a context, when set.
    """

    tools: list[BaseTool]
    budget: ToolBudget = field(default_factory=ToolBudget)
    audit: ToolExecutionAudit | None = None
    access_policy: ToolAccessPolicy | None = None
    _context_aware: frozenset[str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Note which tools take the invocation context."""
        self._context_aware = frozenset(
            tool.spec.name
            for tool in self.tools
            if "context" in inspect.signature(tool.call).parameters
        )

    def list_tools(self) -> list[ToolSpec]:
        """List the specs of every tool in the catalog."""
        return [tool.spec for tool in self.tools]

    async def invoke(  # noqa: PLR0913 - caller policy and catalog overrides are independent
        self,
        name: str,
        arguments: dict[str, object],
        *,
        context: ToolInvocationContext,
        budget: ToolBudget | None = None,
        spec: ToolSpec | None = None,
        enabled: bool = True,
        defaults: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Check one call, run its tool under ``context`` and check what it returns.

        A tool whose ``call`` takes no ``context`` still runs, for tools written against
        the earlier contract. A ``tenant_id`` the tool's spec declares must name the
        context's tenant, or the call fails as an invariant error before the tool runs.

        Args:
            name: The tool to run.
            arguments: The tool's arguments, already bound to the context's tenant.
            context: Who calls, in which tenant and with which scope.
            budget: The caller's limits, narrowed against the shared ones.
            spec: The tool's spec as configured, in place of its own.
            enabled: Whether the configuration enables the tool.
            defaults: Configured argument defaults, overridden by ``arguments``.

        Returns:
            The tool's result.

        Raises:
            PermissionError: The tool is disabled, or the access policy refuses it.
            ValueError: The tool is unknown, or the call or its result breaks a budget or
                schema.
            HarborInvariantError: The ``tenant_id`` argument names another tenant than
                the context's.
        """
        token = None
        try:
            if not enabled or (
                self.access_policy is not None and not self.access_policy.allowed(context, name)
            ):
                raise PermissionError(f"tool {name} is disabled")
            tool = next((item for item in self.tools if item.spec.name == name), None)
            if tool is None:
                raise ValueError(f"Unknown tool: {name}")
            values = {**(defaults or {}), **arguments}
            active_spec = spec or tool.spec
            _require_context_tenant(active_spec, values, context)
            selected = self.budget.narrowed(budget) if budget is not None else self.budget
            selected.check_call(active_spec, values)
            token = current_invocation.set(context)
            if name in self._context_aware:
                result = await tool.call(
                    values, principal_id=context.access.principal_id, context=context
                )
            else:
                result = await tool.call(values, principal_id=context.access.principal_id)
            selected.check_results(result_count(result))
            selected.check_output(result)
            selected.check_output_schema(result, active_spec.output_schema)
        except BaseException:
            if self.audit is not None:
                await self.audit.record(context, name, "error")
            raise
        finally:
            if token is not None:
                current_invocation.reset(token)
        if self.audit is not None:
            await self.audit.record(context, name, "success" if result.get("ok", True) else "error")
        return result


def _require_context_tenant(
    spec: ToolSpec, values: Mapping[str, object], context: ToolInvocationContext
) -> None:
    """Refuse a declared ``tenant_id`` that names another tenant than the context's.

    The MCP registry sets the argument to the context's tenant before every call, so only
    a caller that skips that step trips this. A tool binds its cursors and references to
    the argument's tenant while it reads under the context, so the two must agree.
    """
    properties = spec.input_schema.get("properties")
    if not isinstance(properties, dict) or _TENANT_ARGUMENT not in properties:
        return
    if _TENANT_ARGUMENT in values and values[_TENANT_ARGUMENT] != str(context.access.tenant_id):
        raise HarborInvariantError("the tenant argument differs from the invocation context")
