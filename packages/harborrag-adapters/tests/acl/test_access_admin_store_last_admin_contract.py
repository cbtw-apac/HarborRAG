"""Every AccessAdminStore keeps a tenant administrable: no change removes its last admin.

A tenant admin is a user in a group holding an ADMIN grant on the whole tenant, with no
project and no source. ``bootstrap-admin --reissue`` needs one, so a member removal or a
grant revocation that takes a tenant's last admins away is refused with
``HarborInUseError`` and writes nothing. A tenant with no admin before the change is never
refused. Key revocation is never refused. Each case names the mutant it kills.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta

import pytest

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
    _ChangeWriter,
)
from harborrag_core.contracts.errors import HarborInUseError
from harborrag_core.schemas.ids import (
    GrantId,
    GroupId,
    TenantId,
    UserId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_admin import (
    LAST_ADMIN_MESSAGE,
    AccessChange,
    AuditActor,
    GrantRevocation,
    MembershipRemoval,
    NewGrant,
    NewGroup,
    NewMembership,
    NewUser,
    tenant_of,
)
from harborrag_core.security.canary_corpus import (
    CANARY_ISSUED_AT,
    CBTW,
    PROJECT_INTERNAL,
    TENANT_B,
    canary_project_id,
)
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef

from .conftest import POSTGRES_WORLD, AdminWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

CBTW_ID = TenantId(CBTW)
TENANT_B_ID = TenantId(TENANT_B)
AT = CANARY_ISSUED_AT + timedelta(days=1)
ADMIN_GROUP = "ACL-Admins"
OPEN_REMOVAL_WAIT_SECONDS = 1.0
"""Less than the store's 2 s lock wait, so a blocked insert fails here, not as unavailable."""
CONCURRENT_ROUNDS = 3
"""Rounds of two concurrent changes; each round adds a second admin first."""


def _actor(world: AdminWorld) -> AuditActor:
    """Return the ``acl.admin`` user acting with its own key."""
    return AuditActor(f"user:{world.user_id('acl.admin')}", world.key_id("acl.admin"))


async def _apply(world: AdminWorld, change: AccessChange) -> bool:
    return await world.store.apply(change, actor=_actor(world), at=AT)


async def _tenant_admin_grant(world: AdminWorld, group_name: str = ADMIN_GROUP) -> GrantId:
    """Return the ID of the one grant the group holds, its tenant-wide admin grant."""
    caller = Caller(CallerKind.SERVICE, world.group_id(group_name), CBTW_ID)
    _, grants = await world.reader.caller_grants(caller)
    (grant,) = grants
    assert (grant.role, grant.target) == (GrantRole.ADMIN, ResourceRef(CBTW_ID))
    return grant.grant_id


async def _new_user(world: AdminWorld, email: str) -> UserId:
    user = NewUser(CBTW_ID, new_user_id(), email, "Synthetic Person")
    await _apply(world, user)
    return user.user_id


async def _new_group(
    world: AdminWorld,
    name: str,
    *,
    target: ResourceRef,
    role: GrantRole = GrantRole.ADMIN,
    members: tuple[UserId, ...] = (),
) -> tuple[GroupId, GrantId]:
    """Create a group of the target's tenant, give it ``role`` on ``target``, add ``members``.

    Args:
        world: Store under test.
        name: Group name.
        target: What the group's one grant covers.
        role: Role of that grant.
        members: Users who join the group.

    Returns:
        The group's ID and its grant's ID.
    """
    tenant_id = target.tenant_id
    group = NewGroup(tenant_id, new_group_id(), name)
    grant = Grant(new_grant_id(), group.group_id, target, role)
    await _apply(world, group)
    await _apply(world, NewGrant(grant))
    for user_id in members:
        await _apply(world, NewMembership(tenant_id, group.group_id, user_id))
    return group.group_id, grant.grant_id


async def _assert_refused(
    world: AdminWorld, change: AccessChange, details: Mapping[str, object]
) -> None:
    """Apply ``change``, expect the last-admin refusal with ``details``, and see nothing written."""
    tenant_id = tenant_of(change)
    counts = await world.row_counts()
    audit = await world.audit_rows(tenant_id)

    with pytest.raises(HarborInUseError) as info:
        await _apply(world, change)

    assert str(info.value) == LAST_ADMIN_MESSAGE
    assert info.value.details == details
    assert await world.row_counts() == counts
    assert await world.audit_rows(tenant_id) == audit


def _admins(world: AdminWorld, *user_ids: UserId) -> dict[str, list[str]]:
    """Return the refusal details naming ``ACL-Admins`` and its members ``user_ids``."""
    return {
        "admin_group_ids": [world.group_id(ADMIN_GROUP)],
        "admin_user_ids": sorted(user_ids),
    }


async def test_removing_the_last_admin_member_is_in_use_and_writes_nothing(
    admin_world: AdminWorld,
) -> None:
    """``acl.admin`` is the only member of the only tenant-admin group: it cannot leave.

    Mutant killed: the store removes the membership without the last-admin check, so the
    tenant is left with no admin and ``bootstrap-admin --reissue`` answers 404.
    """
    admin = admin_world.user_id("acl.admin")
    change = MembershipRemoval(CBTW_ID, admin_world.group_id(ADMIN_GROUP), admin)

    await _assert_refused(admin_world, change, _admins(admin_world, admin))


async def test_revoking_the_last_tenant_admin_grant_is_in_use_and_writes_nothing(
    admin_world: AdminWorld,
) -> None:
    """The only tenant-wide admin grant cannot be revoked while it is the last one.

    Mutant killed: the store revokes the grant without the last-admin check.
    """
    grant_id = await _tenant_admin_grant(admin_world)

    await _assert_refused(
        admin_world,
        GrantRevocation(CBTW_ID, grant_id),
        _admins(admin_world, admin_world.user_id("acl.admin")),
    )
    assert await admin_world.store.find_grant(CBTW_ID, grant_id) is not None


@pytest.mark.parametrize("decoy", ["memberless_admin_group", "project_admin", "tenant_reader"])
async def test_a_user_who_is_no_tenant_admin_keeps_nothing_administrable(
    admin_world: AdminWorld, decoy: str
) -> None:
    """Only a member of a group holding ADMIN on the whole tenant counts as a tenant admin.

    Each decoy looks like a second admin but is not one: a tenant admin group with no
    member, a member of a project's admin group, and a member of a tenant-wide reader
    group. Mutants killed: counting tenant admin grants instead of their members,
    ignoring the grant's project, and ignoring its role.
    """
    other = await _new_user(admin_world, "decoy.user@example.com")
    match decoy:
        case "memberless_admin_group":
            await _new_group(admin_world, "Empty-Admins", target=ResourceRef(CBTW_ID))
        case "project_admin":
            project = ResourceRef(CBTW_ID, canary_project_id(PROJECT_INTERNAL))
            await _new_group(admin_world, "Project-Admins", target=project, members=(other,))
        case "tenant_reader":
            await _new_group(
                admin_world,
                "Tenant-Readers",
                target=ResourceRef(CBTW_ID),
                role=GrantRole.READER,
                members=(other,),
            )
    admin = admin_world.user_id("acl.admin")
    change = MembershipRemoval(CBTW_ID, admin_world.group_id(ADMIN_GROUP), admin)

    await _assert_refused(admin_world, change, _admins(admin_world, admin))


@pytest.mark.parametrize(
    ("change", "companion"),
    [
        ("member", "same_group"),
        ("member", "other_group"),
        ("member", "same_user_in_other_group"),
        ("grant", "other_group"),
    ],
)
async def test_removal_succeeds_while_another_tenant_admin_remains(
    admin_world: AdminWorld, change: str, companion: str
) -> None:
    """A removal or revocation goes through, with one audit row, while an admin remains.

    The companion is a second member of ``ACL-Admins``, a member of another tenant admin
    group, or ``acl.admin`` itself through another tenant admin group. Mutants killed: a
    check that refuses every change to a tenant admin group whatever remains, and a check
    that counts only the members of the changed group.
    """
    admin = admin_world.user_id("acl.admin")
    admin_group = admin_world.group_id(ADMIN_GROUP)
    match companion:
        case "same_group":
            other = await _new_user(admin_world, "second.admin@example.com")
            await _apply(admin_world, NewMembership(CBTW_ID, admin_group, other))
        case "other_group":
            other = await _new_user(admin_world, "second.admin@example.com")
            await _new_group(
                admin_world, "Second-Admins", target=ResourceRef(CBTW_ID), members=(other,)
            )
        case "same_user_in_other_group":
            await _new_group(
                admin_world, "Second-Admins", target=ResourceRef(CBTW_ID), members=(admin,)
            )
    removal: AccessChange = (
        MembershipRemoval(CBTW_ID, admin_group, admin)
        if change == "member"
        else GrantRevocation(CBTW_ID, await _tenant_admin_grant(admin_world))
    )
    audit_before = len(await admin_world.audit_rows(CBTW_ID))

    assert await _apply(admin_world, removal) is True

    assert len(await admin_world.audit_rows(CBTW_ID)) == audit_before + 1


@pytest.mark.parametrize("change", ["member", "grant"])
async def test_changes_that_cut_no_tenant_admin_are_never_refused(
    admin_world: AdminWorld, change: str
) -> None:
    """TENANT-B has no admin at all, yet its reader member and reader grant can each go.

    Each case starts from the corpus, so the reader grant is revoked while ``B-Staff``
    still has its member. Mutants killed: a check that refuses every member removal or
    grant revocation in a tenant without an admin, and a revoked grant taken for a tenant
    admin grant whatever its role, which refuses because the group still has a member.
    """
    b_staff = admin_world.group_id("B-Staff")
    _, (b_grant,) = await admin_world.reader.caller_grants(
        Caller(CallerKind.SERVICE, b_staff, TENANT_B_ID)
    )
    removal: AccessChange = (
        MembershipRemoval(TENANT_B_ID, b_staff, admin_world.user_id("tenantb.user"))
        if change == "member"
        else GrantRevocation(TENANT_B_ID, b_grant.grant_id)
    )

    assert await _apply(admin_world, removal) is True


async def test_revoking_an_orphaned_admin_grant_in_a_tenant_without_admin_succeeds(
    admin_world: AdminWorld,
) -> None:
    """A tenant with no admin user before the change loses none, so the revocation goes.

    TENANT-B gets a tenant admin group with no member. Its grant makes nobody an admin,
    and dropping it re-opens ``bootstrap-admin`` for the tenant. Mutant killed: a check
    that refuses whenever no admin is left after the change, even when none was there
    before.
    """
    _, grant_id = await _new_group(admin_world, "B-Admins", target=ResourceRef(TENANT_B_ID))
    audit_before = len(await admin_world.audit_rows(TENANT_B_ID))

    assert await _apply(admin_world, GrantRevocation(TENANT_B_ID, grant_id)) is True

    assert await admin_world.store.find_grant(TENANT_B_ID, grant_id) is None
    rows = (await admin_world.audit_rows(TENANT_B_ID))[audit_before:]
    assert [(row["action"], row["target_id"]) for row in rows] == [("grant.revoked", grant_id)]


async def test_an_all_tenants_admin_grant_counts_as_a_tenant_admin(
    admin_world: AdminWorld,
) -> None:
    """A member of a group holding an ALL admin grant is a tenant admin, as bootstrap says.

    ``bootstrap-admin`` and ``reissue_admin_key`` both count an ALL admin grant, which has
    no project and no source, as admin on the whole tenant. ``apply`` creates no ALL grant,
    so the test seeds one. ``acl.admin`` may then leave while the ALL admin remains, and
    the ALL grant is the one refused. Mutant killed: a tenant admin grant that must also
    not be ALL, which refuses ``acl.admin`` leaving and then lets the last ALL admin go.
    """
    other = await _new_user(admin_world, "all.admin@example.com")
    group = NewGroup(CBTW_ID, new_group_id(), "All-Admins")
    all_grant = Grant(
        new_grant_id(), group.group_id, ResourceRef(CBTW_ID, all_tenants=True), GrantRole.ADMIN
    )
    await _apply(admin_world, group)
    await admin_world.seed_grant(all_grant)
    await _apply(admin_world, NewMembership(CBTW_ID, group.group_id, other))
    admin = admin_world.user_id("acl.admin")

    left = await _apply(
        admin_world, MembershipRemoval(CBTW_ID, admin_world.group_id(ADMIN_GROUP), admin)
    )

    assert left is True
    await _assert_refused(
        admin_world,
        GrantRevocation(CBTW_ID, all_grant.grant_id),
        {"admin_group_ids": [group.group_id], "admin_user_ids": [other]},
    )


@pytest.mark.parametrize("world_backend", [POSTGRES_WORLD], indirect=True)
async def test_concurrent_removals_of_the_last_two_admins_leave_one(
    admin_world: AdminWorld,
) -> None:
    """Two admins removed at once, each the other's last companion: exactly one goes.

    Each round adds a new member to ``ACL-Admins``, then removes it and the admin left by
    the previous round in two concurrent transactions. Mutant killed: the store without
    its lock on the tenant row, so both removals pass the check and the tenant is left
    with no admin.
    """
    admin_group = admin_world.group_id(ADMIN_GROUP)
    survivor = admin_world.user_id("acl.admin")
    for round_number in range(CONCURRENT_ROUNDS):
        newcomer = await _new_user(admin_world, f"admin.{round_number}@example.com")
        await _apply(admin_world, NewMembership(CBTW_ID, admin_group, newcomer))
        pair = (survivor, newcomer)

        outcomes = await asyncio.gather(
            *(_apply(admin_world, MembershipRemoval(CBTW_ID, admin_group, user)) for user in pair),
            return_exceptions=True,
        )

        refused = [outcome for outcome in outcomes if isinstance(outcome, HarborInUseError)]
        assert outcomes.count(True) == 1, outcomes
        assert len(refused) == 1, outcomes
        survivor = pair[outcomes.index(refused[0])]
        assert refused[0].details == _admins(admin_world, survivor)
    members = await admin_world.store.list_members(CBTW_ID, admin_group, limit=10, after=None)
    assert [member.user_id for member in members.items] == [survivor]


@pytest.mark.parametrize("world_backend", [POSTGRES_WORLD], indirect=True)
async def test_user_insert_does_not_wait_for_an_open_removal_of_the_tenant(
    admin_world: AdminWorld,
) -> None:
    """Creating a user in the tenant finishes while a removal's tenant lock is held.

    The lock is the one a member removal or grant revocation holds until it commits. A user
    insert takes only ``FOR KEY SHARE`` on the tenant row, which ``FOR NO KEY UPDATE`` does
    not block. Mutant killed: ``FOR UPDATE`` in place of ``FOR NO KEY UPDATE``, which makes
    every user and group insert of the tenant wait for the removal.
    """
    store = admin_world.store
    assert isinstance(store, SqlAccessAdminStore)

    async with store.sessions.begin() as holder:
        await _ChangeWriter(holder, _actor(admin_world), AT)._lock_tenant(CBTW_ID)
        async with asyncio.timeout(OPEN_REMOVAL_WAIT_SECONDS):
            await _new_user(admin_world, "inserted.during.removal@example.com")

    assert await admin_world.store.find_user_by_email(
        CBTW_ID, "inserted.during.removal@example.com"
    )


@dataclass(frozen=True)
class _AdminPath:
    """One tenant admin: a group holding ADMIN on the whole tenant, and its only member.

    Attributes:
        group_id: The admin group.
        grant_id: Its tenant-wide admin grant.
        user_id: Its only member.
    """

    group_id: GroupId
    grant_id: GrantId
    user_id: UserId


@pytest.mark.parametrize("world_backend", [POSTGRES_WORLD], indirect=True)
async def test_concurrent_member_removal_and_grant_revocation_leave_one_admin(
    admin_world: AdminWorld,
) -> None:
    """A removal of one admin and a revocation of the other's grant at once: one goes.

    Each round adds a new admin group with one member, then removes the member of the
    admin left by the previous round while revoking the new group's grant, in two
    concurrent transactions. Mutant killed: the grant revocation without the tenant row
    lock, so it passes its check beside an uncommitted removal and the tenant is left
    with no admin.
    """
    survivor = _AdminPath(
        admin_world.group_id(ADMIN_GROUP),
        await _tenant_admin_grant(admin_world),
        admin_world.user_id("acl.admin"),
    )
    for round_number in range(CONCURRENT_ROUNDS):
        user_id = await _new_user(admin_world, f"grant.admin.{round_number}@example.com")
        group_id, grant_id = await _new_group(
            admin_world,
            f"Round-{round_number}-Admins",
            target=ResourceRef(CBTW_ID),
            members=(user_id,),
        )
        newcomer = _AdminPath(group_id, grant_id, user_id)

        outcomes = await asyncio.gather(
            _apply(admin_world, MembershipRemoval(CBTW_ID, survivor.group_id, survivor.user_id)),
            _apply(admin_world, GrantRevocation(CBTW_ID, newcomer.grant_id)),
            return_exceptions=True,
        )

        refused = [outcome for outcome in outcomes if isinstance(outcome, HarborInUseError)]
        assert outcomes.count(True) == 1, outcomes
        assert len(refused) == 1, outcomes
        survivor = (survivor, newcomer)[outcomes.index(refused[0])]
        assert refused[0].details == {
            "admin_group_ids": [survivor.group_id],
            "admin_user_ids": [survivor.user_id],
        }
