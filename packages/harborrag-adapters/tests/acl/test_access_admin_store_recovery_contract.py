"""Every AccessAdminStore finds an admin by email in one tenant and keeps a moved key's owner."""

from __future__ import annotations

from datetime import timedelta

import pytest

from harborrag_core.schemas.ids import ApiKeyId, TenantId
from harborrag_core.security.access_admin import AuditActor, KeyIssue, KeyRotation
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import CANARY_ISSUED_AT, TENANT_A, TENANT_B
from harborrag_core.security.grants import Caller, CallerKind

from .conftest import AdminWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

TENANT_A_ID = TenantId(TENANT_A)
TENANT_B_ID = TenantId(TENANT_B)
AT = CANARY_ISSUED_AT + timedelta(days=1)
ACTOR = AuditActor.system("bootstrap:ops.engineer")
LEGACY_OWNER = "user-alex"


def _moved_key(owner: Caller, *, legacy_owner: str | None) -> KeyIssue:
    """Return a key for ``owner``, as migration 0055 or a rotation of its key stores it."""
    new_key = generate_key("dev")
    return KeyIssue(
        ApiKeyId(new_key.key_id),
        owner,
        "user-alex-laptop",
        "dev",
        CANARY_ISSUED_AT + timedelta(days=30),
        new_key.secret_hash,
        legacy_owner=legacy_owner,
    )


async def test_find_user_by_email_returns_the_tenants_user_and_writes_nothing(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutants: the lookup matching nobody, and a lookup that audits or writes."""
    counts = await admin_world.row_counts()

    found = await admin_world.store.find_user_by_email(TENANT_A_ID, "hr.user@example.com")

    assert found is not None
    assert (found.user_id, found.tenant_id, found.email) == (
        admin_world.user_id("hr.user"),
        TENANT_A_ID,
        "hr.user@example.com",
    )
    assert await admin_world.row_counts() == counts


async def test_find_user_by_email_never_returns_another_tenants_user(
    admin_world: AdminWorld,
) -> None:
    """An email is looked up in the named tenant only.

    Kills the mutant: the lookup without its tenant condition, which finds a recovery
    key's owner in tenant B for an operator who named the canary tenant.
    """
    in_other_tenant = await admin_world.store.find_user_by_email(
        TENANT_A_ID, "tenantb.user@example.com"
    )
    from_other_side = await admin_world.store.find_user_by_email(TENANT_B_ID, "hr.user@example.com")
    unknown = await admin_world.store.find_user_by_email(TENANT_A_ID, "nobody@example.com")

    assert in_other_tenant is None
    assert from_other_side is None
    assert unknown is None


async def test_rotating_a_moved_key_keeps_its_legacy_owner(admin_world: AdminWorld) -> None:
    """A moved key and the key that rotates it both act for the old owner.

    Kills the mutants: ``legacy_owner`` left out of the key insert, and left out of the
    record ``find_key`` and ``list_keys`` return.
    """
    owner = Caller(CallerKind.SERVICE, admin_world.group_id("Workflow-Service"), TENANT_A_ID)
    moved = _moved_key(owner, legacy_owner=LEGACY_OWNER)
    await admin_world.store.apply(moved, actor=ACTOR, at=CANARY_ISSUED_AT)
    replacement = _moved_key(owner, legacy_owner=LEGACY_OWNER)

    await admin_world.store.apply(
        KeyRotation(TENANT_A_ID, moved.key_id, replacement, grace_ends_at=AT),
        actor=ACTOR,
        at=AT,
    )

    old = await admin_world.store.find_key(TENANT_A_ID, moved.key_id)
    new = await admin_world.store.find_key(TENANT_A_ID, replacement.key_id)
    listed = await admin_world.store.list_keys(TENANT_A_ID, limit=100, after=None)
    assert old is not None
    assert new is not None
    assert (old.legacy_owner, new.legacy_owner) == (LEGACY_OWNER, LEGACY_OWNER)
    by_id = {key.key_id: key for key in listed.items}
    assert by_id[replacement.key_id] == new
    assert by_id[admin_world.key_id("hr.user")].legacy_owner is None
