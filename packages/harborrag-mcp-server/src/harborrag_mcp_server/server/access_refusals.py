"""How an access refusal reads to an MCP or playground client: an outcome and a fixed message.

The text is ``"<outcome>: <fixed message>"`` and never the error's own message, which may
name a tenant or a store. Each outcome keeps its own playground status, so an outage is
never hidden behind not found.
"""

from __future__ import annotations

from types import MappingProxyType

from harborrag_core.contracts.access import AccessOutcome, access_outcome
from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    TenantRequiredError,
)
from harborrag_core.invariants import HarborInvariantError

ACCESS_REFUSALS: tuple[type[Exception], ...] = (
    HarborAuthError,
    HarborNotFoundError,
    HarborAuthorizationUnavailableError,
    TenantRequiredError,
    GraphSearchClosedError,
)
"""The error types ``access_outcome`` maps to a refusal."""

_MESSAGES = MappingProxyType(
    {
        AccessOutcome.UNAUTHENTICATED: "invalid API key",
        AccessOutcome.NOT_FOUND: "not found",
        AccessOutcome.FORBIDDEN: "forbidden",
        AccessOutcome.UNAVAILABLE: "permissions could not be read; retry later",
        AccessOutcome.TENANT_REQUIRED: "tenant_id is required",
    }
)
_STATUSES = MappingProxyType(
    {
        AccessOutcome.UNAUTHENTICATED: 401,
        AccessOutcome.NOT_FOUND: 404,
        AccessOutcome.FORBIDDEN: 403,
        AccessOutcome.UNAVAILABLE: 503,
        AccessOutcome.TENANT_REQUIRED: 400,
    }
)


def refusal_text(error: Exception) -> str:
    """Return the text a client gets for an access refusal.

    Args:
        error: One of ``ACCESS_REFUSALS``.

    Returns:
        ``"<outcome>: <fixed message>"``.
    """
    outcome = _refusal(error)
    return f"{outcome.value}: {_MESSAGES[outcome]}"


def refusal_status(error: Exception) -> int:
    """Return the playground's HTTP status for an access refusal.

    Args:
        error: One of ``ACCESS_REFUSALS``.

    Returns:
        401, 404, 403, 503 or 400.
    """
    return _STATUSES[_refusal(error)]


def _refusal(error: Exception) -> AccessOutcome:
    """Return the refusal ``error`` stands for; anything else is a caller's bug."""
    outcome = access_outcome(error)
    if outcome is None or outcome is AccessOutcome.ALLOWED:
        raise HarborInvariantError(f"{type(error).__name__} is not an access refusal")
    return outcome
