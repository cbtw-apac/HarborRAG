"""Every AccessAdminStore behaves as the port says: one transaction, one audit row, no leaks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Literal

import pytest

from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthorizationUnavailableError,
    HarborInUseError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GrantId,
    GroupId,
    TenantId,
    UserId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_admin import (
    AccessChange,
    AuditAction,
    AuditActor,
    GrantRevocation,
    GroupDeletion,
    KeyIssue,
    KeyRevocation,
    KeyRotation,
    MembershipRemoval,
    NewGrant,
    NewGroup,
    NewMembership,
    NewUser,
    TenantBootstrap,
)
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.api_keys import generate_key, hash_key
from harborrag_core.security.canary_corpus import (
    CANARY_ISSUED_AT,
    CBTW,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef

from .conftest import POSTGRES_WORLD, AdminWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

CBTW_ID = TenantId(CBTW)
TENANT_B_ID = TenantId(TENANT_B)
NO_ROW_TENANT_ID = TenantId("CANARY-NOPE")
AT = CANARY_ISSUED_AT + timedelta(days=1)
KEY_EXPIRY = CANARY_ISSUED_AT + timedelta(days=90)
GRANT_DEFAULT_ROLE = GrantRole.READER
BOOTSTRAP_ACTOR = AuditActor.system("bootstrap")
CHANGE_KINDS = (
    "new-user",
    "new-group",
    "new-membership",
    "membership-removal",
    "group-deletion",
    "new-grant",
    "grant-revocation",
    "key-issue",
    "key-revocation",
    "key-rotation",
)
"""Every kind of change except a bootstrap."""


def _actor(world: AdminWorld) -> AuditActor:
    """Return the ``acl.admin`` user acting with its own key."""
    return AuditActor(f"user:{world.user_id('acl.admin')}", world.key_id("acl.admin"))


def _new_user(email: str = "new.person@example.com") -> NewUser:
    return NewUser(CBTW_ID, new_user_id(), email, "New Person")


def _new_group(name: str = "Support") -> NewGroup:
    return NewGroup(CBTW_ID, new_group_id(), name)


def _group_grant(group_id: GroupId, *, role: GrantRole = GRANT_DEFAULT_ROLE) -> NewGrant:
    return NewGrant(Grant(new_grant_id(), group_id, ResourceRef(CBTW_ID), role))


def _key_issue(owner: Caller, *, expires_at: datetime | None = None) -> KeyIssue:
    new_key = generate_key("dev")
    return KeyIssue(
        ApiKeyId(new_key.key_id),
        owner,
        "ci",
        "dev",
        KEY_EXPIRY if expires_at is None else expires_at,
        new_key.secret_hash,
    )


def _bootstrap(tenant_id: TenantId, group_name: str, email: str) -> TenantBootstrap:
    """Return a bootstrap of ``tenant_id`` with a new user, group, admin grant and key."""
    group_id = new_group_id()
    user_id = new_user_id()
    return TenantBootstrap(
        NewUser(tenant_id, user_id, email, "First Admin"),
        NewGroup(tenant_id, group_id, group_name),
        NewGrant(Grant(new_grant_id(), group_id, ResourceRef(tenant_id), GrantRole.ADMIN)),
        _key_issue(Caller(CallerKind.USER, user_id, tenant_id)),
    )


def _user_caller(world: AdminWorld, name: str) -> Caller:
    return Caller(CallerKind.USER, world.user_id(name), CBTW_ID)


async def _apply(
    world: AdminWorld,
    change: AccessChange,
    *,
    at: datetime = AT,
    actor: AuditActor | None = None,
) -> bool:
    return await world.store.apply(change, actor=actor or _actor(world), at=at)


async def _group_grants(world: AdminWorld, group_name: str) -> tuple[Grant, ...]:
    """Return the grants a group holds, by grant ID."""
    caller = Caller(CallerKind.SERVICE, world.group_id(group_name), CBTW_ID)
    _, grants = await world.reader.caller_grants(caller)
    return grants


async def _assert_changes_nothing[E: Exception](
    world: AdminWorld, change: AccessChange, error: type[E], *, actor: AuditActor | None = None
) -> E:
    """Apply ``change``, expect ``error``, and check no row and no audit entry was written."""
    counts = await world.row_counts()
    audit = await world.audit_rows(CBTW_ID)
    with pytest.raises(error) as info:
        await _apply(world, change, actor=actor)
    assert await world.row_counts() == counts
    assert await world.audit_rows(CBTW_ID) == audit
    return info.value


async def test_new_user_is_added_with_one_audit_row(admin_world: AdminWorld) -> None:
    """Kills the mutant that puts the email or display name in the audit details."""
    change = _new_user()
    before = len(await admin_world.audit_rows(CBTW_ID))

    assert await _apply(admin_world, change) is True

    rows = (await admin_world.audit_rows(CBTW_ID))[before:]
    assert len(rows) == 1
    assert rows[0]["action"] == "user.added"
    assert rows[0]["target_id"] == change.user_id
    assert "@" not in str(rows[0]["details"])
    assert change.display_name not in str(rows[0]["details"])
    assert await admin_world.store.has_user(CBTW_ID, change.user_id)


async def test_duplicate_email_already_exists_naming_existing_user(admin_world: AdminWorld) -> None:
    """Kills the mutant where the duplicate path still writes an audit row."""
    first = _new_user()
    await _apply(admin_world, first)

    error = await _assert_changes_nothing(
        admin_world, _new_user(first.email), HarborAlreadyExistsError
    )

    assert error.details["existing_id"] == first.user_id


async def test_duplicate_group_name_already_exists(admin_world: AdminWorld) -> None:
    """Kills the mutant that lets a second group take a taken name."""
    error = await _assert_changes_nothing(admin_world, _new_group("HR"), HarborAlreadyExistsError)

    assert error.details["existing_id"] == admin_world.group_id("HR")


async def test_same_group_name_in_another_tenant_is_allowed(admin_world: AdminWorld) -> None:
    """Kills the mutant that makes group names unique across tenants."""
    change = NewGroup(TENANT_B_ID, new_group_id(), "HR")

    assert await _apply(admin_world, change, actor=BOOTSTRAP_ACTOR) is True


@pytest.mark.parametrize("kind", ["user", "group", "grant", "key"])
async def test_reused_id_already_exists_naming_it_and_keeps_the_row(
    admin_world: AdminWorld, kind: str
) -> None:
    """A new user, group, grant or key whose ID is taken, even in another tenant, is refused.

    Kills the mutants: the fake storing the new row over the one with the same ID, and the
    SQL store taking an insert that wrote no row as written.
    """
    store = admin_world.store
    b_user = admin_world.user_id("tenantb.user")
    b_group = admin_world.group_id("B-Staff")
    b_key = admin_world.key_id("tenantb.user")
    taken_grant = (await _group_grants(admin_world, "HR"))[0]
    engineering = admin_world.group_id("Engineering")
    reused: dict[str, tuple[AccessChange, str]] = {
        "user": (NewUser(CBTW_ID, b_user, "new.person@example.com", "New Person"), b_user),
        "group": (NewGroup(CBTW_ID, b_group, "Support"), b_group),
        "grant": (
            NewGrant(
                Grant(taken_grant.grant_id, engineering, ResourceRef(CBTW_ID), GRANT_DEFAULT_ROLE)
            ),
            taken_grant.grant_id,
        ),
        "key": (replace(_key_issue(_user_caller(admin_world, "hr.user")), key_id=b_key), b_key),
    }
    change, existing_id = reused[kind]

    error = await _assert_changes_nothing(admin_world, change, HarborAlreadyExistsError)

    assert error.details == {"existing_id": existing_id}
    assert await store.has_user(TENANT_B_ID, b_user)
    b_groups = await store.list_groups(TENANT_B_ID, limit=100, after=None)
    assert [group.group_id for group in b_groups.items] == [b_group]
    assert await store.find_grant(CBTW_ID, taken_grant.grant_id) == taken_grant
    b_key_record = await store.find_key(TENANT_B_ID, b_key)
    assert b_key_record is not None
    assert b_key_record.owner.id == b_user


async def test_duplicate_membership_already_exists_naming_it(admin_world: AdminWorld) -> None:
    """Kills the mutant that adds a member twice or omits ``<group>:<user>`` from the error."""
    hr = admin_world.group_id("HR")
    hr_user = admin_world.user_id("hr.user")

    error = await _assert_changes_nothing(
        admin_world, NewMembership(CBTW_ID, hr, hr_user), HarborAlreadyExistsError
    )

    assert error.details["existing_id"] == f"{hr}:{hr_user}"


async def test_membership_with_user_of_other_tenant_is_unknown_reference(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant that looks a user up without its tenant: a member could cross tenants."""
    change = NewMembership(CBTW_ID, admin_world.group_id("HR"), admin_world.user_id("tenantb.user"))

    await _assert_changes_nothing(admin_world, change, UnknownReferenceError)


async def test_grant_naming_missing_group_is_unknown_reference(admin_world: AdminWorld) -> None:
    """Kills the mutant that stores a grant for a group that does not exist."""
    await _assert_changes_nothing(admin_world, _group_grant(new_group_id()), UnknownReferenceError)


def _grant_naming(world: AdminWorld, field: str, kind: Literal["foreign", "unknown"]) -> NewGrant:
    """Return a CANARY-CBTW grant whose ``field`` names a TENANT-B item or one nobody has."""
    foreign = kind == "foreign"
    group_id = world.group_id("HR")
    project_id, source_id = None, None
    if field == "group_id":
        group_id = world.group_id("B-Staff") if foreign else new_group_id()
    elif field == "project_id":
        project_id = canary_project_id(PROJECT_B if foreign else "nope")
    else:
        project_id = canary_project_id(PROJECT_A)
        source_id = canary_source_id("tenantb" if foreign else "nope")
    target = ResourceRef(CBTW_ID, project_id, source_id)
    return NewGrant(Grant(new_grant_id(), group_id, target, GrantRole.READER))


@pytest.mark.parametrize("field", ["group_id", "project_id", "source_id"])
async def test_grant_naming_other_tenants_item_answers_as_an_unknown_one(
    admin_world: AdminWorld, field: str
) -> None:
    """A TENANT-B group, project or source in a CANARY-CBTW grant is refused as an unknown one.

    Kills the mutant that looks a reference up without its tenant, or refuses a foreign one
    with another error, message or field, which would tell a caller that the item exists.
    """
    foreign = _grant_naming(admin_world, field, "foreign")
    unknown = _grant_naming(admin_world, field, "unknown")

    foreign_error = await _assert_changes_nothing(admin_world, foreign, UnknownReferenceError)
    unknown_error = await _assert_changes_nothing(admin_world, unknown, UnknownReferenceError)

    assert (str(foreign_error), foreign_error.details) == (
        str(unknown_error),
        unknown_error.details,
    )
    assert foreign_error.details == {"field": field}


async def test_grant_with_source_from_other_project_is_unknown_reference(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant that leaves this check to the database key, which gives no reason."""
    grant = Grant(
        new_grant_id(),
        admin_world.group_id("HR"),
        ResourceRef(CBTW_ID, canary_project_id(PROJECT_INTERNAL), canary_source_id("cpm")),
        GrantRole.READER,
    )

    error = await _assert_changes_nothing(admin_world, NewGrant(grant), UnknownReferenceError)

    assert "source" in str(error)
    assert "project" in str(error)
    assert error.details == {"field": "source_id"}


async def test_duplicate_grant_any_role_already_exists_naming_grant(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant that treats a grant with another role as a different grant."""
    hr = admin_world.group_id("HR")
    existing = next(
        grant for grant in await _group_grants(admin_world, "HR") if grant.target.source_id
    )
    again = Grant(new_grant_id(), hr, existing.target, GrantRole.ADMIN)

    error = await _assert_changes_nothing(admin_world, NewGrant(again), HarborAlreadyExistsError)

    assert error.details["existing_id"] == existing.grant_id


async def test_revoked_grant_disappears_from_reader_with_one_audit_row(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant that revokes without auditing, or audits without revoking."""
    grant = (await _group_grants(admin_world, "HR"))[0]
    before = len(await admin_world.audit_rows(CBTW_ID))

    assert await _apply(admin_world, GrantRevocation(CBTW_ID, grant.grant_id)) is True

    loaded = await admin_world.reader.load_key(admin_world.key_id("hr.user"))
    assert loaded is not None
    assert grant.grant_id not in {held.grant_id for held in loaded.grants}
    assert await admin_world.store.find_grant(CBTW_ID, grant.grant_id) is None
    rows = (await admin_world.audit_rows(CBTW_ID))[before:]
    assert [(row["action"], row["target_id"]) for row in rows] == [
        ("grant.revoked", grant.grant_id)
    ]


@pytest.mark.parametrize("foreign", [False, True], ids=["unknown", "other-tenant"])
async def test_revoking_unknown_or_foreign_tenant_grant_is_not_found_and_writes_nothing(
    admin_world: AdminWorld, *, foreign: bool
) -> None:
    """Kills the mutant that finds a grant without its tenant: one tenant could revoke another's."""
    hr_grant = (await _group_grants(admin_world, "HR"))[0]
    change = (
        GrantRevocation(TENANT_B_ID, hr_grant.grant_id)
        if foreign
        else GrantRevocation(CBTW_ID, GrantId("gnt_missing"))
    )

    error = await _assert_changes_nothing(admin_world, change, HarborNotFoundError)

    assert str(error) == "not found"
    assert await admin_world.store.find_grant(CBTW_ID, hr_grant.grant_id) == hr_grant


async def test_removing_missing_membership_is_not_found(admin_world: AdminWorld) -> None:
    """Kills the mutant that reports success for a membership that does not exist."""
    change = MembershipRemoval(
        CBTW_ID, admin_world.group_id("Engineering"), admin_world.user_id("hr.user")
    )

    await _assert_changes_nothing(admin_world, change, HarborNotFoundError)


async def test_delete_group_in_use_lists_what_remains_and_changes_nothing(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant that deletes the group before checking what still uses it."""
    hr_grants = await _group_grants(admin_world, "HR")
    assert len(hr_grants) == 2

    error = await _assert_changes_nothing(
        admin_world, GroupDeletion(CBTW_ID, admin_world.group_id("HR")), HarborInUseError
    )

    assert error.details == {
        "grant_ids": sorted(grant.grant_id for grant in hr_grants),
        "member_user_ids": [admin_world.user_id("hr.user")],
        "key_ids": [],
    }
    assert await _group_grants(admin_world, "HR") == hr_grants


async def test_delete_group_with_service_key_lists_the_key(admin_world: AdminWorld) -> None:
    """Kills the mutant that ignores keys: a group that owns a key could be deleted."""
    group = admin_world.group_id("Workflow-Service")

    error = await _assert_changes_nothing(
        admin_world, GroupDeletion(CBTW_ID, group), HarborInUseError
    )

    assert error.details["key_ids"] == [admin_world.key_id("workflow.service")]


async def test_delete_group_whose_only_key_is_revoked_lists_the_revoked_key(
    admin_world: AdminWorld,
) -> None:
    """A revoked key row still uses its group, so the group cannot be deleted (D7).

    Kills the mutant that counts only live keys: SQL then trips the key's foreign key, and
    the fake deletes the group under a key that still names it.
    """
    group = _new_group()
    issue = _key_issue(Caller(CallerKind.SERVICE, group.group_id, CBTW_ID))
    await _apply(admin_world, group)
    await _apply(admin_world, issue)
    await _apply(admin_world, KeyRevocation(CBTW_ID, issue.key_id, "retired"))

    error = await _assert_changes_nothing(
        admin_world, GroupDeletion(CBTW_ID, group.group_id), HarborInUseError
    )

    assert error.details == {"grant_ids": [], "member_user_ids": [], "key_ids": [issue.key_id]}
    record = await admin_world.store.find_key(CBTW_ID, issue.key_id)
    assert record is not None
    assert record.revoked_at == AT


@pytest.mark.parametrize("foreign", [False, True], ids=["unknown", "other-tenant"])
async def test_delete_unknown_or_foreign_group_is_not_found(
    admin_world: AdminWorld, *, foreign: bool
) -> None:
    """Kills the mutant that finds a group without its tenant."""
    change = (
        GroupDeletion(TENANT_B_ID, admin_world.group_id("HR"))
        if foreign
        else GroupDeletion(CBTW_ID, new_group_id())
    )

    await _assert_changes_nothing(admin_world, change, HarborNotFoundError, actor=BOOTSTRAP_ACTOR)


async def test_delete_unused_group_writes_one_audit_row(admin_world: AdminWorld) -> None:
    """Kills the mutant that deletes a group without auditing it."""
    group = _new_group()
    await _apply(admin_world, group)
    counts = await admin_world.row_counts()
    before = len(await admin_world.audit_rows(CBTW_ID))

    assert await _apply(admin_world, GroupDeletion(CBTW_ID, group.group_id)) is True

    rows = (await admin_world.audit_rows(CBTW_ID))[before:]
    assert [(row["action"], row["target_id"]) for row in rows] == [
        ("group.deleted", group.group_id)
    ]
    assert (await admin_world.row_counts())["acl_groups"] == counts["acl_groups"] - 1


async def test_issued_key_loads_through_the_reader(admin_world: AdminWorld) -> None:
    """Kills the mutant that audits a key issue without storing the key or its hash."""
    issue = _key_issue(_user_caller(admin_world, "hr.user"))

    assert await _apply(admin_world, issue) is True

    loaded = await admin_world.reader.load_key(issue.key_id)
    assert loaded is not None
    assert loaded.secret_hash == issue.secret_hash
    assert loaded.caller == issue.owner
    assert loaded.expires_at == issue.expires_at
    assert loaded.revoked_at is None
    assert loaded.group_ids == {admin_world.group_id("HR"), admin_world.group_id("Recruitment")}


async def test_revoke_key_twice_second_is_noop_without_audit(admin_world: AdminWorld) -> None:
    """Kills the mutant where the second revocation overwrites ``revoked_at`` or audits again."""
    key_id = admin_world.key_id("hr.user")
    before = len(await admin_world.audit_rows(CBTW_ID))

    first = await _apply(admin_world, KeyRevocation(CBTW_ID, key_id, "left"), at=AT)
    second = await _apply(
        admin_world, KeyRevocation(CBTW_ID, key_id, "again"), at=AT + timedelta(days=1)
    )

    assert (first, second) == (True, False)
    record = await admin_world.store.find_key(CBTW_ID, key_id)
    assert record is not None
    assert record.revoked_at == AT
    rows = (await admin_world.audit_rows(CBTW_ID))[before:]
    assert [row["action"] for row in rows] == ["key.revoked"]


async def test_revocation_reason_never_reaches_the_audit_row(admin_world: AdminWorld) -> None:
    """Kills the mutant that copies the free-text revocation reason into the audit details."""
    reason = "reason-with-private-detail"

    await _apply(admin_world, KeyRevocation(CBTW_ID, admin_world.key_id("hr.user"), reason))

    assert reason not in str(await admin_world.audit_rows(CBTW_ID))


async def test_revoke_unknown_key_is_not_found(admin_world: AdminWorld) -> None:
    """Kills the mutant that reports a missing key as an already revoked one."""
    await _assert_changes_nothing(
        admin_world, KeyRevocation(CBTW_ID, ApiKeyId("0" * 24), "x"), HarborNotFoundError
    )


async def test_rotate_key_shortens_old_expiry_adds_new_key_one_audit_row(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant that leaves the old expiry alone or writes two audit rows."""
    old_id = admin_world.key_id("hr.user")
    new_key = _key_issue(_user_caller(admin_world, "hr.user"))
    grace = AT + timedelta(days=3)
    before = len(await admin_world.audit_rows(CBTW_ID))

    assert await _apply(admin_world, KeyRotation(CBTW_ID, old_id, new_key, grace)) is True

    old = await admin_world.store.find_key(CBTW_ID, old_id)
    assert old is not None
    assert old.expires_at == grace
    assert await admin_world.reader.load_key(new_key.key_id) is not None
    rows = (await admin_world.audit_rows(CBTW_ID))[before:]
    assert [row["action"] for row in rows] == ["key.rotated"]
    assert rows[0]["details"] == {"old_key_id": old_id, "new_key_id": new_key.key_id}


async def test_rotate_key_never_extends_the_old_expiry(admin_world: AdminWorld) -> None:
    """Kills the mutant that sets the old expiry to the grace end even when that is later."""
    old_id = admin_world.key_id("hr.user")
    new_key = _key_issue(_user_caller(admin_world, "hr.user"))

    await _apply(
        admin_world,
        KeyRotation(CBTW_ID, old_id, new_key, KEY_EXPIRY + timedelta(days=3)),
    )

    old = await admin_world.store.find_key(CBTW_ID, old_id)
    assert old is not None
    assert old.expires_at == KEY_EXPIRY


@pytest.mark.parametrize("state", ["revoked", "expired"])
async def test_rotate_revoked_or_expired_key_is_not_found(
    admin_world: AdminWorld, state: str
) -> None:
    """Kills the mutant that lets a dead key be rotated back to life."""
    old_id = admin_world.key_id("hr.user")
    at = AT
    if state == "revoked":
        await _apply(admin_world, KeyRevocation(CBTW_ID, old_id, "left"))
    else:
        at = KEY_EXPIRY + timedelta(seconds=1)
    new_key = _key_issue(_user_caller(admin_world, "hr.user"), expires_at=at + timedelta(days=30))
    counts = await admin_world.row_counts()
    audit = await admin_world.audit_rows(CBTW_ID)

    with pytest.raises(HarborNotFoundError):
        rotation = KeyRotation(CBTW_ID, old_id, new_key, at)
        await _apply(admin_world, rotation, at=at, actor=BOOTSTRAP_ACTOR)

    assert await admin_world.row_counts() == counts
    assert await admin_world.audit_rows(CBTW_ID) == audit
    assert await admin_world.reader.load_key(new_key.key_id) is None


async def test_bootstrap_writes_one_audit_row_and_refuses_a_second(
    resources_only_admin_world: AdminWorld,
) -> None:
    """Kills the mutant that bootstraps a tenant twice or audits each part separately."""
    world = resources_only_admin_world
    bootstrap = _bootstrap(CBTW_ID, "Tenant-Admins", "first.admin@example.com")
    admin_grant = bootstrap.grant.grant
    before = await world.row_counts()

    assert await world.store.apply(bootstrap, actor=BOOTSTRAP_ACTOR, at=AT) is True

    after = await world.row_counts()
    assert {table: after[table] - before[table] for table in after} == {
        "tenants": 0,
        "acl_users": 1,
        "acl_groups": 1,
        "acl_group_memberships": 1,
        "acl_grants": 1,
        "acl_api_keys": 1,
        "acl_audit_log": 1,
    }
    [row] = await world.audit_rows(CBTW_ID)
    assert (row["action"], row["actor"], row["actor_key_id"]) == (
        "tenant.bootstrapped",
        "system:bootstrap",
        None,
    )
    loaded = await world.reader.load_key(bootstrap.key.key_id)
    assert loaded is not None
    assert loaded.grants == (admin_grant,)

    second = _bootstrap(CBTW_ID, "Other-Admins", "second.admin@example.com")
    with pytest.raises(HarborAlreadyExistsError) as info:
        await world.store.apply(second, actor=BOOTSTRAP_ACTOR, at=AT)
    assert info.value.details["existing_id"] == admin_grant.grant_id
    assert await world.row_counts() == after
    assert len(await world.audit_rows(CBTW_ID)) == 1


async def test_bootstrap_of_a_new_tenant_creates_its_tenant_row(
    resources_only_admin_world: AdminWorld,
) -> None:
    """Kills the mutant that refuses a tenant without a row, so a new tenant cannot be bootstrapped."""
    world = resources_only_admin_world
    tenant = TenantId("CANARY-FRESH")
    bootstrap = _bootstrap(tenant, "Tenant-Admins", "fresh.admin@example.com")
    before = await world.row_counts()
    assert not (await world.reader.locate(tenant, Narrowing())).tenant_exists

    assert await world.store.apply(bootstrap, actor=BOOTSTRAP_ACTOR, at=AT) is True

    assert (await world.row_counts())["tenants"] == before["tenants"] + 1
    assert (await world.reader.locate(tenant, Narrowing())).tenant_exists
    assert len(await world.audit_rows(tenant)) == 1


@pytest.mark.parametrize("world_backend", [POSTGRES_WORLD], indirect=True)
async def test_concurrent_bootstraps_with_different_group_names_one_wins(
    resources_only_admin_world: AdminWorld,
) -> None:
    """Two bootstraps of one tenant at once, under different group names: exactly one wins.

    The tenant already has its ``tenants`` row and the group names differ, so only the lock
    on the tenant row serializes the two transactions. Kills the mutant that drops
    ``FOR UPDATE`` from that lock: both find no admin grant and both write one.
    """
    world = resources_only_admin_world
    first = _bootstrap(CBTW_ID, "Tenant-Admins", "first.admin@example.com")
    second = _bootstrap(CBTW_ID, "Other-Admins", "second.admin@example.com")

    outcomes = await asyncio.gather(
        world.store.apply(first, actor=BOOTSTRAP_ACTOR, at=AT),
        world.store.apply(second, actor=BOOTSTRAP_ACTOR, at=AT),
        return_exceptions=True,
    )

    refused = [outcome for outcome in outcomes if isinstance(outcome, HarborAlreadyExistsError)]
    assert len(refused) == 1, outcomes
    winner = first if outcomes[0] is True else second
    assert outcomes.count(True) == 1
    assert refused[0].details == {"existing_id": winner.grant.grant.grant_id}
    assert (await world.row_counts())["acl_grants"] == 1
    assert len(await world.audit_rows(CBTW_ID)) == 1


async def test_every_audit_row_names_actor_and_key(admin_world: AdminWorld) -> None:
    """Every action, key revocation and rotation included, audits the actor and its key.

    Also pins what the stored rows give back: ``occurred_at`` timezone-aware and equal to
    ``at``, oldest row first, and the ``grant.added`` details with JSON nulls and the role.
    Kills the mutants that audit a fixed actor, drop the actor's key ID, or order the
    audit rows by anything but insertion.
    """
    actor = _actor(admin_world)
    group = _new_group()
    user = _new_user()
    hr_user = admin_world.user_id("hr.user")
    grant = _group_grant(group.group_id)
    issue = _key_issue(Caller(CallerKind.USER, hr_user, CBTW_ID))
    rotation = KeyRotation(
        CBTW_ID,
        admin_world.key_id("eng.user"),
        _key_issue(_user_caller(admin_world, "eng.user")),
        AT + timedelta(days=3),
    )
    changes: list[tuple[AccessChange, AuditAction]] = [
        (user, AuditAction.USER_ADDED),
        (group, AuditAction.GROUP_CREATED),
        (NewMembership(CBTW_ID, group.group_id, user.user_id), AuditAction.MEMBER_ADDED),
        (MembershipRemoval(CBTW_ID, group.group_id, user.user_id), AuditAction.MEMBER_REMOVED),
        (grant, AuditAction.GRANT_ADDED),
        (GrantRevocation(CBTW_ID, grant.grant.grant_id), AuditAction.GRANT_REVOKED),
        (issue, AuditAction.KEY_ISSUED),
        (KeyRevocation(CBTW_ID, issue.key_id, "left"), AuditAction.KEY_REVOKED),
        (rotation, AuditAction.KEY_ROTATED),
        (GroupDeletion(CBTW_ID, group.group_id), AuditAction.GROUP_DELETED),
    ]
    before = len(await admin_world.audit_rows(CBTW_ID))

    for change, _ in changes:
        await admin_world.store.apply(change, actor=actor, at=AT)

    rows = (await admin_world.audit_rows(CBTW_ID))[before:]
    assert [row["action"] for row in rows] == [action for _, action in changes]
    assert {row["actor"] for row in rows} == {actor.principal_id}
    assert {row["actor_key_id"] for row in rows} == {actor.key_id}
    assert {row["occurred_at"] for row in rows} == {AT}
    assert {row["tenant_id"] for row in rows} == {CBTW}
    details = {row["action"]: row["details"] for row in rows}
    assert details[AuditAction.GRANT_ADDED] == {
        "group_id": group.group_id,
        "project_id": None,
        "source_id": None,
        "role": "reader",
    }
    assert details[AuditAction.KEY_REVOKED] == {"owner": f"user:{hr_user}"}


@pytest.mark.parametrize(
    "case",
    [
        "group",
        "user",
        "project",
        "source",
        "owner",
    ],
)
async def test_unknown_reference_names_its_field(admin_world: AdminWorld, case: str) -> None:
    """Kills the mutant that omits ``details["field"]`` or names the wrong one."""
    hr = admin_world.group_id("HR")
    hr_user = admin_world.user_id("hr.user")
    changes: dict[str, AccessChange] = {
        "group": NewMembership(CBTW_ID, new_group_id(), hr_user),
        "user": NewMembership(CBTW_ID, hr, new_user_id()),
        "project": NewGrant(
            Grant(
                new_grant_id(),
                hr,
                ResourceRef(CBTW_ID, canary_project_id("nope")),
                GrantRole.READER,
            )
        ),
        "source": NewGrant(
            Grant(
                new_grant_id(),
                hr,
                ResourceRef(CBTW_ID, canary_project_id(PROJECT_A), canary_source_id("nope")),
                GrantRole.READER,
            )
        ),
        "owner": _key_issue(Caller(CallerKind.USER, new_user_id(), CBTW_ID)),
    }

    error = await _assert_changes_nothing(admin_world, changes[case], UnknownReferenceError)

    assert error.details == {"field": f"{case}_id" if case != "owner" else "owner"}


def _in_tenant_without_row(world: AdminWorld, kind: str) -> AccessChange:
    """Return a change of ``kind`` in a tenant with no row, naming CANARY-CBTW's IDs."""
    tenant = NO_ROW_TENANT_ID
    hr = world.group_id("HR")
    hr_user = world.user_id("hr.user")
    hr_key = world.key_id("hr.user")
    owner = Caller(CallerKind.USER, hr_user, tenant)
    changes: dict[str, Callable[[], AccessChange]] = {
        "new-user": lambda: NewUser(tenant, new_user_id(), "lost.person@example.com", "Lost"),
        "new-group": lambda: NewGroup(tenant, new_group_id(), "Lost"),
        "new-membership": lambda: NewMembership(tenant, hr, hr_user),
        "membership-removal": lambda: MembershipRemoval(tenant, hr, hr_user),
        "group-deletion": lambda: GroupDeletion(tenant, hr),
        "new-grant": lambda: NewGrant(
            Grant(new_grant_id(), hr, ResourceRef(tenant), GrantRole.READER)
        ),
        "grant-revocation": lambda: GrantRevocation(tenant, new_grant_id()),
        "key-issue": lambda: _key_issue(owner),
        "key-revocation": lambda: KeyRevocation(tenant, hr_key, "left"),
        "key-rotation": lambda: KeyRotation(tenant, hr_key, _key_issue(owner), AT),
    }
    return changes[kind]()


@pytest.mark.parametrize("kind", CHANGE_KINDS)
async def test_change_in_a_tenant_without_a_row_is_an_unknown_tenant(
    admin_world: AdminWorld, kind: str
) -> None:
    """Every change but a bootstrap needs a ``tenants`` row, and the tenant is checked first.

    The change names CANARY-CBTW's group, user and key, so any other check would refuse it
    with another field or as not found. Kills the mutants: the tenant check left out of a
    change, and the tenant checked after the change's other references.
    """
    change = _in_tenant_without_row(admin_world, kind)

    error = await _assert_changes_nothing(admin_world, change, UnknownReferenceError)

    assert error.details == {"field": "tenant_id"}


async def test_list_users_pages_by_id_without_gaps_or_repeats(admin_world: AdminWorld) -> None:
    """Kills the mutant that uses ``>=`` on ``after``, which repeats the boundary row."""
    store = admin_world.store
    everything = await store.list_users(CBTW_ID, limit=100, after=None)
    ids = [user.user_id for user in everything.items]
    assert ids == sorted(ids)
    assert len(ids) == 4
    assert everything.next_cursor is None

    walked: list[UserId] = []
    after: str | None = None
    pages = 0
    for _ in range(len(ids) + 1):
        page = await store.list_users(CBTW_ID, limit=1, after=after)
        pages += 1
        walked.extend(user.user_id for user in page.items)
        after = page.next_cursor
        if after is None:
            break

    assert walked == ids
    assert pages == len(ids)
    exact = await store.list_users(CBTW_ID, limit=len(ids), after=None)
    assert exact.next_cursor is None
    short = await store.list_users(CBTW_ID, limit=3, after=None)
    assert short.next_cursor == ids[2]
    assert (await store.list_users(CBTW_ID, limit=3, after=short.next_cursor)).items[
        0
    ].user_id == ids[3]


async def test_lists_are_tenant_scoped(admin_world: AdminWorld) -> None:
    """Kills the mutant that drops the tenant filter from a list, leaking another tenant."""
    store = admin_world.store
    b_user = admin_world.user_id("tenantb.user")
    b_group = admin_world.group_id("B-Staff")
    b_key = admin_world.key_id("tenantb.user")

    cbtw_users = await store.list_users(CBTW_ID, limit=100, after=None)
    cbtw_groups = await store.list_groups(CBTW_ID, limit=100, after=None)
    cbtw_grants = await store.list_grants(CBTW_ID, group_id=None, limit=100, after=None)
    cbtw_keys = await store.list_keys(CBTW_ID, limit=100, after=None)
    b_users = await store.list_users(TENANT_B_ID, limit=100, after=None)
    b_groups = await store.list_groups(TENANT_B_ID, limit=100, after=None)
    b_members = await store.list_members(TENANT_B_ID, b_group, limit=100, after=None)
    b_grants = await store.list_grants(TENANT_B_ID, group_id=None, limit=100, after=None)
    b_keys = await store.list_keys(TENANT_B_ID, limit=100, after=None)

    assert b_user not in {user.user_id for user in cbtw_users.items}
    assert b_group not in {group.group_id for group in cbtw_groups.items}
    assert {grant.target.tenant_id for grant in cbtw_grants.items} == {CBTW_ID}
    assert b_key not in {key.key_id for key in cbtw_keys.items}
    assert [user.user_id for user in b_users.items] == [b_user]
    assert [group.group_id for group in b_groups.items] == [b_group]
    assert [user.user_id for user in b_members.items] == [b_user]
    assert [grant.group_id for grant in b_grants.items] == [b_group]
    assert [key.key_id for key in b_keys.items] == [b_key]


@pytest.mark.parametrize("foreign", [False, True], ids=["unknown", "other-tenant"])
async def test_list_members_of_unknown_or_foreign_group_is_not_found(
    admin_world: AdminWorld, *, foreign: bool
) -> None:
    """Kills the mutant that lists the members of another tenant's group."""
    group = admin_world.group_id("B-Staff") if foreign else new_group_id()

    with pytest.raises(HarborNotFoundError):
        await admin_world.store.list_members(CBTW_ID, group, limit=10, after=None)


async def test_list_grants_filters_by_group(admin_world: AdminWorld) -> None:
    """Kills the mutant that ignores the ``group_id`` filter."""
    hr = admin_world.group_id("HR")

    page = await admin_world.store.list_grants(CBTW_ID, group_id=hr, limit=100, after=None)
    unknown = await admin_world.store.list_grants(
        CBTW_ID, group_id=new_group_id(), limit=100, after=None
    )

    assert [grant.grant_id for grant in page.items] == [
        grant.grant_id for grant in await _group_grants(admin_world, "HR")
    ]
    assert {grant.group_id for grant in page.items} == {hr}
    assert unknown.items == ()


async def test_list_keys_hold_no_secret_and_show_revocation(admin_world: AdminWorld) -> None:
    """Kills the mutants that list a key's secret hash or hide a revocation."""
    revoked = admin_world.key_id("hr.user")
    await _apply(admin_world, KeyRevocation(CBTW_ID, revoked, "left"))
    hashes = {admin_world.key_id(name): hash_key(raw) for name, raw in admin_world.raw_keys.items()}

    page = await admin_world.store.list_keys(CBTW_ID, limit=100, after=None)

    assert len(page.items) == 5
    assert {key.key_id: key.revoked_at for key in page.items}[revoked] == AT
    assert [key.revoked_at for key in page.items if key.key_id != revoked] == [None] * 4
    listed = repr(page)
    for key in page.items:
        assert hashes[key.key_id] not in listed


async def _listed_grant_ids(world: AdminWorld, *, project: str) -> list[GrantId]:
    """Return the grant IDs of the CBTW grants that name ``project``, sorted, from the listing."""
    page = await world.store.list_grants(CBTW_ID, group_id=None, limit=100, after=None)
    return sorted(
        grant.grant_id
        for grant in page.items
        if grant.target.project_id == canary_project_id(project)
    )


async def test_grants_naming_lists_project_and_source_grants(admin_world: AdminWorld) -> None:
    """Kills the mutants that miss a source or project grant, or answer across tenants.

    A source asks for the grants on it. A project asks for the grants on it and on any of
    its sources, sorted. A tenant grant never names one, and a project of another tenant
    has none.
    """
    store = admin_world.store
    project_a = canary_project_id(PROJECT_A)
    b_grant = Grant(
        new_grant_id(),
        admin_world.group_id("B-Staff"),
        ResourceRef(TENANT_B_ID, canary_project_id(PROJECT_B)),
        GrantRole.READER,
    )
    await _apply(admin_world, NewGrant(b_grant), actor=BOOTSTRAP_ACTOR)

    rhr = await store.grants_naming(
        CBTW_ID, project_id=project_a, source_id=canary_source_id("rhr")
    )
    finance = await store.grants_naming(
        CBTW_ID, project_id=project_a, source_id=canary_source_id("finance")
    )
    whole_project = await store.grants_naming(CBTW_ID, project_id=project_a)
    internal = await store.grants_naming(CBTW_ID, project_id=canary_project_id(PROJECT_INTERNAL))
    foreign = await store.grants_naming(CBTW_ID, project_id=canary_project_id(PROJECT_B))
    own_tenant_of_b = await store.grants_naming(
        TENANT_B_ID, project_id=canary_project_id(PROJECT_B)
    )

    assert len(rhr) == 2
    assert finance == ()
    assert len(whole_project) == 5
    assert list(whole_project) == await _listed_grant_ids(admin_world, project=PROJECT_A)
    assert list(internal) == await _listed_grant_ids(admin_world, project=PROJECT_INTERNAL)
    assert len(internal) == 1
    assert set(rhr) <= set(whole_project)
    assert list(rhr) == sorted(rhr)
    assert foreign == ()
    assert own_tenant_of_b == (b_grant.grant_id,)


async def test_grants_naming_writes_nothing(admin_world: AdminWorld) -> None:
    """Kills the mutant that audits or writes while it only reads."""
    counts = await admin_world.row_counts()

    await admin_world.store.grants_naming(CBTW_ID, project_id=canary_project_id(PROJECT_A))

    assert await admin_world.row_counts() == counts


@pytest.mark.parametrize(
    "call",
    [
        "apply",
        "find_grant",
        "find_key",
        "has_user",
        "find_user_by_email",
        "list_users",
        "list_groups",
        "list_members",
        "list_grants",
        "list_keys",
        "grants_naming",
    ],
)
async def test_store_failure_raises_unavailable(admin_world: AdminWorld, call: str) -> None:
    """Kills the mutant that answers from stale or empty data when the store is down."""
    hr = admin_world.group_id("HR")
    hr_key = admin_world.key_id("hr.user")
    hr_user = admin_world.user_id("hr.user")
    actor = _actor(admin_world)
    counts = await admin_world.row_counts()
    await admin_world.break_store()
    store = admin_world.store
    calls: dict[str, Callable[[], Awaitable[object]]] = {
        "apply": lambda: store.apply(_new_user(), actor=actor, at=AT),
        "find_grant": lambda: store.find_grant(CBTW_ID, GrantId("gnt_x")),
        "find_key": lambda: store.find_key(CBTW_ID, hr_key),
        "has_user": lambda: store.has_user(CBTW_ID, hr_user),
        "find_user_by_email": lambda: store.find_user_by_email(CBTW_ID, "hr.user@example.com"),
        "list_users": lambda: store.list_users(CBTW_ID, limit=1, after=None),
        "list_groups": lambda: store.list_groups(CBTW_ID, limit=1, after=None),
        "list_members": lambda: store.list_members(CBTW_ID, hr, limit=1, after=None),
        "list_grants": lambda: store.list_grants(CBTW_ID, group_id=None, limit=1, after=None),
        "list_keys": lambda: store.list_keys(CBTW_ID, limit=1, after=None),
        "grants_naming": lambda: store.grants_naming(
            CBTW_ID, project_id=canary_project_id(PROJECT_A)
        ),
    }

    with pytest.raises(HarborAuthorizationUnavailableError):
        await calls[call]()

    assert await admin_world.row_counts() == counts
