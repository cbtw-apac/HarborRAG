"""Values and the port of the access admin operations."""

from __future__ import annotations

from dataclasses import fields
from datetime import UTC, datetime
from typing import get_args

import pytest

from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.access import AccessAdminStore
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GroupId,
    ProjectId,
    TenantId,
    UserId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security import Caller, CallerKind, Grant, GrantRole, ResourceRef
from harborrag_core.security.access_admin import (
    AccessChange,
    AccessExplanation,
    AdminPage,
    AuditActor,
    GrantRevocation,
    GroupDeletion,
    IssuedKey,
    KeyIssue,
    KeyRecord,
    KeyRevocation,
    KeyRotation,
    MembershipRemoval,
    NewGrant,
    NewGroup,
    NewMembership,
    NewUser,
    TenantBootstrap,
    normalize_email,
    tenant_of,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("CANARY-TENANT-A")
NOW = datetime(2026, 12, 6, tzinfo=UTC)
OWNER = Caller(CallerKind.USER, new_user_id(), TENANT)


def test_normalize_email_lowercases_and_strips() -> None:
    """One person has one spelling, whatever the case and surrounding spaces typed."""
    assert normalize_email(" HR.User@Example.com ") == "hr.user@example.com"


@pytest.mark.parametrize(
    "raw",
    ["ünï@example.com", "\u212a@example.com", "no-at", "a@b@c", "a" * 309 + "@example.com"],
    ids=["non-ascii", "kelvin-sign", "no-at", "two-ats", "321-chars"],
)
def test_normalize_email_rejects_non_ascii_and_malformed(raw: str) -> None:
    """A non-ASCII, malformed or over-long email is refused.

    Mutant killed: the spelling checked after lowercasing, which turns the Kelvin sign
    U+212A into ``k``, so two spellings name one user.
    """
    with pytest.raises(ValueError, match="email"):
        normalize_email(raw)


def test_new_user_requires_normalized_email() -> None:
    """A new user's email is already normalized."""
    with pytest.raises(ValueError, match="normalized"):
        NewUser(TENANT, new_user_id(), "HR.User@example.com", "HR User")
    NewUser(TENANT, new_user_id(), "hr.user@example.com", "HR User")


@pytest.mark.parametrize(
    "name", ["", "   ", " HR", "HR ", "x" * 129], ids=["empty", "blank", "lead", "trail", "129"]
)
def test_new_group_rejects_blank_unstripped_or_long_name(name: str) -> None:
    """Kills the mutant that drops the name check: a blank or padded group would be creatable."""
    with pytest.raises(ValueError, match="group name"):
        NewGroup(TENANT, new_group_id(), name)


def test_new_group_accepts_valid_names() -> None:
    """A stripped name of 1 to 128 characters is accepted."""
    NewGroup(TENANT, new_group_id(), "HR")
    NewGroup(TENANT, new_group_id(), "x" * 128)


def _bootstrap(
    *,
    user: TenantId = TENANT,
    group: TenantId = TENANT,
    grant: TenantId = TENANT,
    key: TenantId = TENANT,
) -> TenantBootstrap:
    group_id = new_group_id()
    user_id = new_user_id()
    target = Grant(new_grant_id(), group_id, ResourceRef(grant), GrantRole.ADMIN)
    return TenantBootstrap(
        NewUser(user, user_id, "first.admin@example.com", "First Admin"),
        NewGroup(group, group_id, "Admins"),
        NewGrant(target),
        KeyIssue(
            ApiKeyId("key_1"),
            Caller(CallerKind.USER, user_id, key),
            "first",
            "dev",
            NOW,
            secret_hash="h",
        ),
    )


def test_tenant_bootstrap_accepts_one_tenant() -> None:
    """A bootstrap whose parts all name one tenant is accepted."""
    _bootstrap()


@pytest.mark.parametrize("part", ["user", "group", "grant", "key"])
def test_tenant_bootstrap_rejects_a_part_of_another_tenant(part: str) -> None:
    """A bootstrap's user, group, grant and key all belong to one tenant.

    Mutant killed: the one-tenant check removed, so a mixed-tenant bootstrap is
    representable.
    """
    other = TenantId("CANARY-TENANT-B")

    with pytest.raises(ValueError, match="one tenant"):
        _bootstrap(**{part: other})


def _bootstrap_parts(
    *,
    grant_group: GroupId | None = None,
    role: GrantRole = GrantRole.ADMIN,
    project: str | None = None,
    key_owner: UserId | None = None,
    key_kind: CallerKind = CallerKind.USER,
) -> TenantBootstrap:
    group_id = new_group_id()
    user_id = new_user_id()
    target = ResourceRef(TENANT, None if project is None else ProjectId(project))
    return TenantBootstrap(
        NewUser(TENANT, user_id, "first.admin@example.com", "First Admin"),
        NewGroup(TENANT, group_id, "Admins"),
        NewGrant(Grant(new_grant_id(), grant_group or group_id, target, role)),
        KeyIssue(
            ApiKeyId("key_1"),
            Caller(key_kind, key_owner or user_id, TENANT),
            "first",
            "dev",
            NOW,
            secret_hash="h",
        ),
    )


def test_tenant_bootstrap_rejects_a_grant_for_another_group() -> None:
    """A bootstrap's admin grant names the bootstrap's own group.

    Mutant killed: the grant-group check removed, so the admin grant would dangle.
    """
    with pytest.raises(ValueError, match="bootstrap group"):
        _bootstrap_parts(grant_group=new_group_id())


@pytest.mark.parametrize(
    ("role", "project"),
    [(GrantRole.READER, None), (GrantRole.INGESTOR, None), (GrantRole.ADMIN, "project-a")],
    ids=["reader", "ingestor", "project-admin"],
)
def test_tenant_bootstrap_rejects_a_grant_that_is_not_tenant_admin(
    role: GrantRole, project: str | None
) -> None:
    """Kills the mutant that drops the role and target check: a bootstrap could leave no admin."""
    with pytest.raises(ValueError, match="admin grant on the whole tenant"):
        _bootstrap_parts(role=role, project=project)


@pytest.mark.parametrize("case", ["other-user", "service"])
def test_tenant_bootstrap_rejects_a_key_of_another_owner(case: str) -> None:
    """Kills the mutant that drops the owner check: the key would belong to nobody in the bootstrap."""
    if case == "other-user":
        with pytest.raises(ValueError, match="bootstrap user"):
            _bootstrap_parts(key_owner=new_user_id())
    else:
        with pytest.raises(ValueError, match="bootstrap user"):
            _bootstrap_parts(key_kind=CallerKind.SERVICE)


def test_key_rotation_rejects_new_key_of_another_tenant() -> None:
    """Kills the mutant that removes the check: a rotation could move a key across tenants."""
    other = Caller(CallerKind.USER, new_user_id(), TenantId("CANARY-TENANT-B"))
    new_key = KeyIssue(ApiKeyId("key_2"), other, "n", "dev", NOW, secret_hash="h")

    with pytest.raises(ValueError, match="tenant"):
        KeyRotation(TENANT, ApiKeyId("key_1"), new_key, NOW)

    KeyRotation(
        TENANT,
        ApiKeyId("key_1"),
        KeyIssue(ApiKeyId("key_2"), OWNER, "n", "dev", NOW, secret_hash="h"),
        NOW,
    )


def test_new_grant_rejects_all_tenants_target() -> None:
    """Kills the mutant that drops the check: ALL grants would then be creatable."""
    grant = Grant(
        new_grant_id(), new_group_id(), ResourceRef(TENANT, all_tenants=True), GrantRole.READER
    )

    with pytest.raises(ValueError, match="all tenants"):
        NewGrant(grant)


@pytest.mark.parametrize("legacy_owner", ["", "user:usr_x"], ids=["empty", "colon"])
def test_key_issue_rejects_a_legacy_owner_that_could_read_as_a_principal(
    legacy_owner: str,
) -> None:
    """A legacy owner is never blank and never reads as ``user:<id>`` or ``group:<id>``.

    Mutant killed: the legacy owner check removed, so a key could carry an old owner that
    the database check refuses only as an unattributed race.
    """
    with pytest.raises(ValueError, match="legacy owner"):
        KeyIssue(ApiKeyId("key_1"), OWNER, "ci", "dev", NOW, "h", legacy_owner=legacy_owner)

    assert KeyIssue(ApiKeyId("key_1"), OWNER, "ci", "dev", NOW, "h", legacy_owner="user-alex")


def test_key_issue_and_issued_key_hide_secrets_in_repr() -> None:
    """Kills the mutant that drops ``repr=False``: the hash or raw key would reach logs."""
    issue = KeyIssue(ApiKeyId("key_1"), OWNER, "ci", "dev", NOW, secret_hash="HASH-SECRET")
    issued = IssuedKey(ApiKeyId("key_1"), OWNER, "ci", NOW, raw_key="RAW-SECRET")

    assert "HASH-SECRET" not in repr(issue)
    assert "RAW-SECRET" not in repr(issued)


def test_audit_actor_system_prefix() -> None:
    """A built-in process acts as ``system:<name>`` with no key."""
    actor = AuditActor.system("bootstrap")

    assert actor.principal_id == "system:bootstrap"
    assert actor.key_id is None


def test_admin_page_holds_items_and_cursor() -> None:
    """A page keeps its items and the cursor to the next page."""
    page = AdminPage(items=("a", "b"), next_cursor="b")

    assert page.items == ("a", "b")
    assert page.next_cursor == "b"


def test_key_record_has_no_secret_field() -> None:
    """Kills the mutant that adds a secret hash field to the listing record."""
    assert not [field.name for field in fields(KeyRecord) if "hash" in field.name]


def test_access_admin_store_protocol_is_runtime_checkable() -> None:
    """An object without the store's methods is not an ``AccessAdminStore``."""
    assert not isinstance(object(), AccessAdminStore)


def test_access_explanation_holds_labels() -> None:
    """An explanation keeps the decision and the document's labels."""
    explanation = AccessExplanation(
        allowed=False, grant_id=None, reason=None, labels=SourceLabels("t", "p", "s")
    )

    assert explanation.allowed is False
    assert explanation.labels.source_id == "s"


def test_tenant_of_names_the_tenant_of_every_change_kind() -> None:
    """Kills the mutant that reads a change's tenant from the wrong part, or not at all."""
    group_id = new_group_id()
    user_id = new_user_id()
    owner = Caller(CallerKind.USER, user_id, TENANT)
    key = KeyIssue(ApiKeyId("0" * 24), owner, "ci", "dev", NOW, secret_hash="0" * 64)
    admin_grant = NewGrant(Grant(new_grant_id(), group_id, ResourceRef(TENANT), GrantRole.ADMIN))
    changes: list[AccessChange] = [
        NewUser(TENANT, user_id, "first.admin@example.com", "First Admin"),
        NewGroup(TENANT, group_id, "Tenant-Admins"),
        NewMembership(TENANT, group_id, user_id),
        MembershipRemoval(TENANT, group_id, user_id),
        GroupDeletion(TENANT, group_id),
        admin_grant,
        GrantRevocation(TENANT, new_grant_id()),
        key,
        KeyRevocation(TENANT, key.key_id, "left"),
        KeyRotation(TENANT, key.key_id, key, NOW),
        TenantBootstrap(
            NewUser(TENANT, user_id, "first.admin@example.com", "First Admin"),
            NewGroup(TENANT, group_id, "Tenant-Admins"),
            admin_grant,
            key,
        ),
    ]

    assert {type(change) for change in changes} == set(get_args(AccessChange))
    assert {tenant_of(change) for change in changes} == {TENANT}
