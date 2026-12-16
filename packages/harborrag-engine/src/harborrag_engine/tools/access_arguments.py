"""The access request a tool call must pass before its tool runs.

Identity never comes from tool arguments: the caller is the verified key on the invocation
context. ``tenant_id`` only narrows a call to one tenant the caller's grants reach. A tool
name missing from the action map gets the reader check, so no tool skips the access check.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import Action
from harborrag_core.security.context import ALL_TENANTS
from harborrag_engine.security.access_admin_inputs import MAX_TENANT_ID_LENGTH
from harborrag_engine.security.access_service import AccessRequest

from .describe_graph import DescribeGraphTool
from .reader_catalog import FETCH_EVIDENCE_SPEC, GET_DOCUMENT_CONTEXT_SPEC
from .retrieval_inputs import optional_text
from .whoami import WHOAMI_TOOL

_TENANT_ARGUMENT = "tenant_id"

CALLER_ONLY_TOOLS = frozenset({WHOAMI_TOOL, DescribeGraphTool.spec.name})
"""Tools that read no tenant's data: they need a caller but no access check."""

_TOOL_ACTIONS: Mapping[str, Action] = MappingProxyType(
    {
        FETCH_EVIDENCE_SPEC.name: Action.READ_DOCUMENT,
        GET_DOCUMENT_CONTEXT_SPEC.name: Action.READ_DOCUMENT,
    }
)
"""The tools whose action is not ``SEARCH``."""


def tool_action(tool_name: str) -> Action:
    """Return the action a call of ``tool_name`` asks to perform.

    Every name outside the action map searches, unknown ones included, so each gets the
    reader check.
    """
    return _TOOL_ACTIONS.get(tool_name, Action.SEARCH)


def access_request(tool_name: str, arguments: Mapping[str, object]) -> AccessRequest:
    """Build the access request for one tool call.

    Only ``tenant_id`` is read. Every other argument, identity included, is ignored.

    Args:
        tool_name: Name of the tool called.
        arguments: Arguments as the client sent them.

    Returns:
        The tool's action, with the named tenant, or ``None`` for the caller's own.

    Raises:
        HarborValidationError: ``tenant_id`` is present but is not a string of 1 to 128
            characters once stripped, or it is ``*``.
    """
    return AccessRequest(tool_action(tool_name), named_tenant(arguments))


def named_tenant(arguments: Mapping[str, object]) -> TenantId | None:
    """Return the stripped tenant the arguments name, or ``None`` when they name none.

    ``*`` once meant every tenant. It is refused, so it never reaches the access check as
    a literal tenant. Any other surface that takes a tenant from a caller, such as a
    query parameter, checks it here too.

    Args:
        arguments: The caller's arguments or query parameters; only ``tenant_id`` is read.

    Returns:
        The named tenant, or ``None`` when ``tenant_id`` is absent.

    Raises:
        HarborValidationError: ``tenant_id`` is present but is not a string of 1 to 128
            characters once stripped, or it is ``*``.
    """
    named = optional_text(arguments, _TENANT_ARGUMENT)
    if named is None:
        return None
    if named == ALL_TENANTS:
        raise HarborValidationError(f"{_TENANT_ARGUMENT} must name one tenant, not {ALL_TENANTS}")
    if len(named) > MAX_TENANT_ID_LENGTH:
        raise HarborValidationError(
            f"{_TENANT_ARGUMENT} must be at most {MAX_TENANT_ID_LENGTH} characters"
        )
    return TenantId(named)
