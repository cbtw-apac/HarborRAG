"""``access_outcome``: one vocabulary of access refusals for HTTP, MCP and the decision record."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.access import AccessOutcome, access_outcome
from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    HarborUnavailableError,
    HarborValidationError,
    TenantRequiredError,
)
from harborrag_core.contracts.tools import ToolInvocationContext
from harborrag_core.security import AccessContext

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (HarborAuthError("x"), AccessOutcome.UNAUTHENTICATED),
        (HarborAuthError("x", forbidden=True), AccessOutcome.FORBIDDEN),
        (HarborNotFoundError("x"), AccessOutcome.NOT_FOUND),
        (HarborAuthorizationUnavailableError("x"), AccessOutcome.UNAVAILABLE),
        (TenantRequiredError("x"), AccessOutcome.TENANT_REQUIRED),
        (GraphSearchClosedError("x"), AccessOutcome.FORBIDDEN),
    ],
)
def test_access_outcome_maps_each_access_error(
    error: BaseException, expected: AccessOutcome
) -> None:
    """Each access error maps to the outcome HTTP and MCP report for it.

    Kills, one per row: a rejected key read as forbidden (401 becomes 403); forbidden auth
    read as unauthenticated (403 becomes 401); not found read as forbidden, which tells
    the caller the item exists; a permission outage mapped to ``None``, which reports it
    as a backend failure; tenant required read as not found, which hides that the caller
    must name a tenant; and a closed graph read as unavailable.
    """
    assert access_outcome(error) is expected


@pytest.mark.parametrize(
    "error",
    [ValueError("x"), HarborValidationError("x"), HarborUnavailableError("qdrant")],
)
def test_access_outcome_is_none_for_other_errors(error: BaseException) -> None:
    """Kills: a vector-store outage reported as a permission outage; validation as a decision."""
    assert access_outcome(error) is None


def test_tool_invocation_context_caller_defaults_to_none() -> None:
    """Existing constructor sites stay valid without a caller."""
    assert ToolInvocationContext(access=AccessContext.system("T")).caller is None
