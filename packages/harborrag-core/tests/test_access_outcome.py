"""``access_outcome``: one vocabulary of access refusals for HTTP, MCP and the decision record."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.access import AccessOutcome, access_outcome
from harborrag_core.contracts.errors import (
    ClosedUnderAclError,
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


def test_access_outcome_maps_closed_under_acl_to_forbidden() -> None:
    """A route closed to every caller is a forbidden refusal.

    Kills: the mapping missing, so a closed route is recorded as allowed and a closed reader
    inside an MCP tool is reported as ``backend_unavailable``.
    """
    assert access_outcome(ClosedUnderAclError()) is AccessOutcome.FORBIDDEN


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ValueError("x"), id="value_error"),
        pytest.param(HarborValidationError("x"), id="validation"),
        pytest.param(HarborUnavailableError("qdrant"), id="backend_outage"),
        pytest.param(
            ExceptionGroup("task group", [ValueError("x"), HarborUnavailableError("qdrant")]),
            id="group_without_access_error",
        ),
    ],
)
def test_access_outcome_is_none_for_other_errors(error: BaseException) -> None:
    """An error that is not an access refusal maps to no outcome.

    Kills: a vector-store outage reported as a permission outage; validation read as an
    access decision; and, for ``group_without_access_error``, a group with no access error
    read as ``unavailable``.
    """
    assert access_outcome(error) is None


@pytest.mark.parametrize(
    "group",
    [
        pytest.param(ExceptionGroup("task group", [HarborNotFoundError("x")]), id="one_member"),
        pytest.param(
            ExceptionGroup("task group", [ValueError("x"), HarborNotFoundError("x")]),
            id="after_other_error",
        ),
        pytest.param(
            ExceptionGroup("outer", [ExceptionGroup("inner", [HarborNotFoundError("x")])]),
            id="nested",
        ),
        pytest.param(
            BaseExceptionGroup("task group", [KeyboardInterrupt(), HarborNotFoundError("x")]),
            id="base_group",
        ),
    ],
)
def test_access_outcome_reads_the_access_error_inside_a_group(group: BaseException) -> None:
    """An access error a ``TaskGroup`` wraps maps to its own outcome, not to allowed or none.

    Kills, one per case:
    - ``one_member``: groups not unwrapped, so the refusal is recorded as allowed.
    - ``after_other_error``: a non-access member that makes the whole group ``None``.
    - ``nested``: no recursion into a group inside the group.
    - ``base_group``: only ``ExceptionGroup`` unwrapped, so a group that also holds a
      ``KeyboardInterrupt`` is missed.
    """
    assert access_outcome(group) is AccessOutcome.NOT_FOUND


@pytest.mark.parametrize("member_order", ["stronger_first", "stronger_last"])
@pytest.mark.parametrize(
    ("stronger", "weaker", "expected"),
    [
        pytest.param(
            HarborAuthError("x"),
            HarborAuthorizationUnavailableError("x"),
            AccessOutcome.UNAUTHENTICATED,
            id="unauthenticated_over_unavailable",
        ),
        pytest.param(
            HarborAuthorizationUnavailableError("x"),
            HarborNotFoundError("x"),
            AccessOutcome.UNAVAILABLE,
            id="unavailable_over_not_found",
        ),
        pytest.param(
            HarborNotFoundError("x"),
            HarborAuthError("x", forbidden=True),
            AccessOutcome.NOT_FOUND,
            id="not_found_over_forbidden",
        ),
        pytest.param(
            HarborAuthError("x", forbidden=True),
            TenantRequiredError("x"),
            AccessOutcome.FORBIDDEN,
            id="forbidden_over_tenant_required",
        ),
    ],
)
def test_access_outcome_of_a_group_is_its_most_restrictive_member(
    stronger: Exception, weaker: Exception, expected: AccessOutcome, member_order: str
) -> None:
    """A group of access errors maps to its most restrictive member, in any order.

    The order is unauthenticated, unavailable, not found, forbidden, tenant required. An
    outage is never hidden behind not found, and not found wins over forbidden, as in the
    role check.

    Kills:
    - ``stronger_last``: the first member decides, so the outcome follows task timing.
    - ``stronger_first``: the last member decides.
    - ``unavailable_over_not_found``: a permission-store outage hidden behind not found.
    - ``not_found_over_forbidden``: forbidden ranked first, which tells the caller that an
      item outside its grants exists.
    - ``unauthenticated_over_unavailable`` and ``forbidden_over_tenant_required``: the two
      outcomes the case names swapped in the ranking.
    """
    members = [stronger, weaker] if member_order == "stronger_first" else [weaker, stronger]

    assert access_outcome(ExceptionGroup("task group", members)) is expected


def test_tool_invocation_context_caller_defaults_to_none() -> None:
    """Existing constructor sites stay valid without a caller.

    Kills: a required ``caller`` argument, which breaks every system and in-process context
    built before callers existed.
    """
    assert ToolInvocationContext(access=AccessContext.system("T")).caller is None
