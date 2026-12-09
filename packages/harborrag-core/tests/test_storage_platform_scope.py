"""The platform scope: a reserved tenant, and the checks repositories make on a context."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from harborrag_core.invariants import HarborInvariantError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.context import PLATFORM_TENANT_ID, AccessContext

pytestmark = pytest.mark.unit

TENANT = StorageOperationContext.for_access(
    AccessContext(principal_id="op", tenant_id=TenantId("engineering")),
    operation_kind="mcp_key.list",
)
PLATFORM = StorageOperationContext.platform("op", operation_kind="mcp_key.verify")


def test_platform_scope_needs_the_reserved_tenant() -> None:
    with pytest.raises(ValidationError, match="platform scope"):
        AccessContext(principal_id="op", tenant_id=TenantId("engineering"), scope="platform")


def test_the_reserved_tenant_is_refused_in_tenant_scope() -> None:
    with pytest.raises(ValidationError, match="platform scope"):
        AccessContext(principal_id="op", tenant_id=PLATFORM_TENANT_ID)


def test_access_context_platform_builds_the_administrative_identity() -> None:
    access = AccessContext.platform("op")

    assert (access.scope, access.tenant_id, access.principal_id) == (
        "platform",
        PLATFORM_TENANT_ID,
        "op",
    )


def test_a_platform_operation_context_keeps_its_kind_and_reports_its_scope() -> None:
    assert PLATFORM.operation_kind == "mcp_key.verify"
    assert PLATFORM.is_platform
    assert PLATFORM.tenant_id == PLATFORM_TENANT_ID
    assert not TENANT.is_platform


def test_require_platform_refuses_a_tenant_context() -> None:
    PLATFORM.require_platform()

    with pytest.raises(HarborInvariantError, match="platform-scoped"):
        TENANT.require_platform()


def test_require_tenant_passes_only_for_that_tenant() -> None:
    TENANT.require_tenant("engineering")

    with pytest.raises(HarborInvariantError, match="not scoped to this tenant"):
        TENANT.require_tenant("other")
    with pytest.raises(HarborInvariantError, match="not scoped to this tenant"):
        PLATFORM.require_tenant("engineering")
    with pytest.raises(HarborInvariantError, match="not scoped to this tenant"):
        PLATFORM.require_tenant(PLATFORM_TENANT_ID)
