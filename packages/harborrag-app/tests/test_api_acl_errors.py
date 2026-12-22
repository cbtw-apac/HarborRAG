"""The ACL access errors map to the status, code and message clients branch on."""

import pytest

from harborrag_app.operations.errors import INTERNAL_MESSAGE, error_body
from harborrag_core.contracts.errors import (
    ClosedUnderAclError,
    GraphSearchClosedError,
    HarborAccessFilterRequiredError,
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    HarborSecurityError,
    TenantRequiredError,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CASES = [
    (HarborAuthError("missing or invalid credentials"), 401, "unauthenticated", None),
    (HarborAuthError("forbidden", forbidden=True), 403, "forbidden", None),
    (HarborNotFoundError("not found"), 404, "not_found", "not found"),
    (
        HarborAuthorizationUnavailableError("permission store unavailable"),
        503,
        "dependency_unavailable",
        None,
    ),
    (TenantRequiredError("tenant_id is required"), 400, "tenant_required", None),
    (GraphSearchClosedError("graph search is closed"), 403, "graph_search_closed", None),
    (ClosedUnderAclError(), 403, "closed_under_acl", "closed under ACL"),
    (
        HarborAccessFilterRequiredError("search of tenant CANARY-TENANT-A without filter"),
        500,
        "access_filter_required",
        INTERNAL_MESSAGE,
    ),
]


@pytest.mark.parametrize(("exc", "status", "code", "message"), CASES)
def test_acl_error_maps_to_status_code_and_message(
    exc: BaseException, status: int, code: str, message: str | None
) -> None:
    """Kills a missing CATALOG entry, which falls back to ``forbidden``.

    Also kills ``access_filter_required`` mapped to 403 through ``HarborSecurityError``,
    and the filter error's own text reaching the client when it is not opaque.
    """
    body = error_body(exc)

    assert (body.status, body.code) == (status, code)
    if message is not None:
        assert body.message == message
    if isinstance(exc, HarborNotFoundError):
        assert body.details is None


def test_closed_under_acl_error_is_a_403_security_error() -> None:
    """Kills a ``ClosedUnderAclError`` that is not a ``HarborSecurityError`` with its code."""
    assert issubclass(ClosedUnderAclError, HarborSecurityError)
    assert ClosedUnderAclError.error_code == "closed_under_acl"
    assert str(ClosedUnderAclError()) == "closed under ACL"
