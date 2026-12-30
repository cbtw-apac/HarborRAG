"""Access IDs and the errors the ACL epic adds."""

from __future__ import annotations

import re
from collections.abc import Callable

import pytest

from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAccessFilterRequiredError,
    HarborAlreadyExistsError,
    HarborConflictError,
    HarborSecurityError,
    TenantRequiredError,
)
from harborrag_core.schemas.ids import (
    GrantId,
    GroupId,
    HarborId,
    UserId,
    new_grant_id,
    new_group_id,
    new_user_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.mark.parametrize(
    ("factory", "prefix", "id_type"),
    [
        (new_user_id, "usr_", UserId),
        (new_group_id, "grp_", GroupId),
        (new_grant_id, "gnt_", GrantId),
    ],
)
def test_new_access_id_is_prefix_plus_32_hex(
    factory: Callable[[], HarborId], prefix: str, id_type: type[HarborId]
) -> None:
    """Each new access ID has its kind's prefix followed by 32 hex digits and the right ID type."""
    value = factory()

    assert isinstance(value, id_type)
    assert re.fullmatch(rf"{prefix}[0-9a-f]{{32}}", value)


def test_new_access_ids_do_not_repeat() -> None:
    """A thousand new user IDs are all different."""
    assert len({new_user_id() for _ in range(1000)}) == 1000


def test_already_exists_error_names_existing_id() -> None:
    """The already-exists error is a conflict with its code and the existing ID in details."""
    error = HarborAlreadyExistsError("membership already exists", existing_id="grp_x:usr_y")

    assert isinstance(error, HarborConflictError)
    assert error.error_code == "already_exists"
    assert error.details == {"existing_id": "grp_x:usr_y"}


@pytest.mark.parametrize(
    ("error_type", "error_code"),
    [
        (HarborAccessFilterRequiredError, "access_filter_required"),
        (GraphSearchClosedError, "graph_search_closed"),
    ],
)
def test_closed_access_errors_are_security_errors(
    error_type: type[HarborSecurityError], error_code: str
) -> None:
    """Each access error is a security error with its fixed error code."""
    assert issubclass(error_type, HarborSecurityError)
    assert error_type.error_code == error_code


def test_tenant_required_error_keeps_its_code() -> None:
    """The tenant-required error keeps the code tenant_required."""
    assert TenantRequiredError.error_code == "tenant_required"
