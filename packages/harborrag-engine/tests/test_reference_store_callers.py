"""A reference handle resolves only for the caller it was issued to."""

from __future__ import annotations

import pytest

from harborrag_engine.tools.references import KnowledgeReferenceStore

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
OWNER = "user:usr_a"
CHUNK_ID = "chk_synthetic_1"


@pytest.mark.parametrize("other_caller", ["user:usr_b", "group:grp_a"])
def test_reference_never_resolves_for_another_caller(other_caller: str) -> None:
    """A handle issued to ``user:usr_a`` resolves to ``None`` for any other caller.

    The other caller is in the same tenant and asks for the same kind, so only the principal
    tells them apart. The owner still resolves the handle.

    Mutant killed: the principal comparison removed from ``resolve``, which hands the owner's
    reference to any caller of the tenant who holds the handle.
    """
    store = KnowledgeReferenceStore()
    handle = store.issue("evidence", CHUNK_ID, tenant_id=TENANT, principal_id=OWNER)

    assert store.resolve(handle, "evidence", tenant_id=TENANT, principal_id=other_caller) is None
    assert store.resolve(handle, "evidence", tenant_id=TENANT, principal_id=OWNER) == CHUNK_ID
