"""Vector access: the refusal rule every vector search runs before any I/O."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.schemas.ids import ProjectId, TenantId
from harborrag_core.schemas.vector import (
    SYSTEM_READ_INDEXES,
    VECTOR_ACCESS_REQUIRED_MESSAGE,
    SystemIndexRead,
    VectorFilter,
    require_vector_access,
)
from harborrag_core.security.context import AccessScope, ScopeCoverage

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("CANARY-TENANT-A")
OTHER_TENANT = TenantId("CANARY-TENANT-B")
PARTIAL_SCOPE = AccessScope(
    tenant_id=TENANT,
    coverage=ScopeCoverage.PARTIAL,
    project_ids=frozenset({ProjectId("EMPLOYEES")}),
)


@pytest.mark.parametrize(
    ("index_name", "allowed"),
    [("memories", True), ("evidence", False), ("entity_summaries", False), ("", False)],
    ids=["memories-ok", "evidence", "entity_summaries", "empty"],
)
def test_system_read_is_allowed_only_on_system_indexes(index_name: str, *, allowed: bool) -> None:
    """Kills a deny-list that blocks only ``evidence``, so a new derived index is read unscoped."""
    if allowed:
        assert SystemIndexRead(index_name).index_name == index_name
    else:
        with pytest.raises(ValueError, match="system"):
            SystemIndexRead(index_name)


@pytest.mark.parametrize(
    ("access", "index_name"),
    [
        (None, "evidence"),
        (VectorFilter(), "evidence"),
        (AccessScope.nothing(TENANT), "evidence"),
        (AccessScope.whole_tenant(OTHER_TENANT), "evidence"),
        (SystemIndexRead("memories"), "evidence"),
    ],
    ids=["none", "vector_filter", "nothing_scope", "other_tenant", "system_read_for_other_index"],
)
def test_require_vector_access_refuses(access: object, index_name: str) -> None:
    """Kills ``None`` read as "no filter", and a removed tenant or index comparison.

    The message is fixed and holds no tenant ID.
    """
    with pytest.raises(HarborAccessFilterRequiredError) as raised:
        require_vector_access(access, index_name=index_name, tenant_id=TENANT)

    assert str(raised.value) == VECTOR_ACCESS_REQUIRED_MESSAGE
    assert TENANT not in str(raised.value)
    assert OTHER_TENANT not in str(raised.value)


@pytest.mark.parametrize(
    "scope",
    [AccessScope.whole_tenant(TENANT), PARTIAL_SCOPE],
    ids=["tenant", "partial"],
)
def test_require_vector_access_returns_a_tenant_or_partial_scope_unchanged(
    scope: AccessScope,
) -> None:
    """Kills a rule that refuses a covering scope or returns a rebuilt copy."""
    assert require_vector_access(scope, index_name="evidence", tenant_id=TENANT) is scope


def test_require_vector_access_returns_a_system_read_of_its_own_index() -> None:
    """Kills a rule that refuses the one system read the memory index makes."""
    read = SystemIndexRead("memories")

    assert require_vector_access(read, index_name="memories", tenant_id=TENANT) is read


def test_system_read_indexes_hold_only_memories() -> None:
    """Kills a widened system list that lets another index be read without a scope."""
    assert SYSTEM_READ_INDEXES == frozenset({"memories"})
