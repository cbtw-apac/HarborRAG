"""Values the access admin operations exchange with the admin store.

These are in-memory values. Secrets (key hashes and raw keys) never appear in a ``repr``.
Audit details hold IDs and the grant role, never an email, a display name, a secret or a
revocation reason.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, assert_never

from harborrag_core.contracts.errors import HarborAuthError, HarborNotFoundError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import ApiKeyId, GrantId, GroupId, TenantId, UserId
from harborrag_core.security.access_rules import (
    FORBIDDEN_MESSAGE,
    INVALID_KEY_MESSAGE,
    NOT_FOUND_MESSAGE,
    DenyReason,
)
from harborrag_core.security.grants import (
    Caller,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
    covers,
)

if TYPE_CHECKING:
    from harborrag_core.ports.access import LoadedKey

MAX_ROTATION_GRACE = timedelta(days=7)
MAX_KEY_LIFETIME = timedelta(days=365)
SHORTEST_KEY_LIFE = timedelta(microseconds=1)
"""The least time after its creation at which a store lets a key expire.

A rotation ends the old key no earlier than this, also when the clock of the process that
rotates it is behind the issuer's.
"""
MAX_ADMIN_PAGE_LIMIT = 100
MAX_EMAIL_LENGTH = 320
MAX_GROUP_NAME_LENGTH = 128
LAST_ADMIN_MESSAGE = "the change would leave the tenant without an admin"
"""Message of the ``HarborInUseError`` that keeps a tenant's last admins in place."""


class AuditAction(StrEnum):
    """What an audit row records."""

    USER_ADDED = "user.added"
    GROUP_CREATED = "group.created"
    GROUP_DELETED = "group.deleted"
    MEMBER_ADDED = "member.added"
    MEMBER_REMOVED = "member.removed"
    GRANT_ADDED = "grant.added"
    GRANT_REVOKED = "grant.revoked"
    KEY_ISSUED = "key.issued"
    KEY_REVOKED = "key.revoked"
    KEY_ROTATED = "key.rotated"
    TENANT_BOOTSTRAPPED = "tenant.bootstrapped"


@dataclass(frozen=True)
class AuditActor:
    """Who made an access change.

    Attributes:
        principal_id: ``user:<id>``, ``group:<id>`` or ``system:<name>``.
        key_id: Key the change was made with, or ``None`` for a system actor.
    """

    principal_id: str
    key_id: ApiKeyId | None = None

    @classmethod
    def system(cls, name: str) -> AuditActor:
        """Return the actor for a built-in process such as a bootstrap."""
        return cls(principal_id=f"system:{name}")


def normalize_email(raw: str) -> str:
    """Strip and lowercase an email so one person has one spelling.

    Args:
        raw: Email as typed.

    Returns:
        The normalized email.

    Raises:
        ValueError: The email is not ASCII, has no single ``@`` between two non-empty
            parts, or is longer than 320 characters.
    """
    typed = raw.strip()
    email = typed.lower()
    local, separator, domain = email.partition("@")
    if (
        not typed.isascii()  # before lowercasing, which turns the Kelvin sign into "k"
        or not separator
        or "@" in domain
        or not local
        or not domain
        or len(email) > MAX_EMAIL_LENGTH
    ):
        raise ValueError("invalid email")
    return email


@dataclass(frozen=True)
class NewUser:
    """A person to add to a tenant.

    Attributes:
        tenant_id: Tenant the user belongs to.
        user_id: Identifier of the new user.
        email: Normalized email, unique in the store whatever its case.
        display_name: Name shown in admin listings.
    """

    tenant_id: TenantId
    user_id: UserId
    email: str
    display_name: str

    def __post_init__(self) -> None:
        """Reject an email that is not already normalized."""
        if self.email != normalize_email(self.email):
            raise ValueError("email must be normalized")


@dataclass(frozen=True)
class NewGroup:
    """A group to create in a tenant.

    Attributes:
        tenant_id: Tenant the group belongs to.
        group_id: Identifier of the new group.
        name: Stripped name of 1 to 128 characters.
    """

    tenant_id: TenantId
    group_id: GroupId
    name: str

    def __post_init__(self) -> None:
        """Reject a name that is blank, unstripped or too long."""
        if self.name != self.name.strip() or not 1 <= len(self.name) <= MAX_GROUP_NAME_LENGTH:
            raise ValueError("group name must be stripped and 1 to 128 characters")


@dataclass(frozen=True)
class NewMembership:
    """A user to add to a group.

    Attributes:
        tenant_id: Tenant of the group and the user.
        group_id: Group to join.
        user_id: User who joins.
    """

    tenant_id: TenantId
    group_id: GroupId
    user_id: UserId

    @property
    def membership_id(self) -> str:
        """``<group_id>:<user_id>``, as the audit row and a duplicate's error name it."""
        return f"{self.group_id}:{self.user_id}"


@dataclass(frozen=True)
class MembershipRemoval:
    """A user to remove from a group.

    Attributes:
        tenant_id: Tenant of the group and the user.
        group_id: Group to leave.
        user_id: User who leaves.
    """

    tenant_id: TenantId
    group_id: GroupId
    user_id: UserId


@dataclass(frozen=True)
class GroupDeletion:
    """A group to delete.

    Attributes:
        tenant_id: Tenant of the group.
        group_id: Group to delete.
    """

    tenant_id: TenantId
    group_id: GroupId


@dataclass(frozen=True)
class NewGrant:
    """A grant to create; ALL grants are never created.

    Attributes:
        grant: Grant to store; its target must not span all tenants.
    """

    grant: Grant

    def __post_init__(self) -> None:
        """Reject a grant that spans all tenants."""
        if self.grant.target.all_tenants:
            raise ValueError("a new grant cannot span all tenants")


@dataclass(frozen=True)
class GrantRevocation:
    """A grant to revoke.

    Attributes:
        tenant_id: Tenant of the grant.
        grant_id: Grant to revoke.
    """

    tenant_id: TenantId
    grant_id: GrantId


@dataclass(frozen=True)
class KeyIssue:
    """An API key to store; only its hash is kept.

    Attributes:
        key_id: Public identifier of the key.
        owner: Person or service group the key acts for.
        name: Label chosen by the admin.
        environment: Environment the key is issued for.
        expires_at: When the key stops being valid, timezone-aware UTC.
        secret_hash: SHA-256 of the whole key; never shown in ``repr``.
        legacy_owner: Old owner, such as ``user-alex``, that a key moved from an earlier
            release acts for, carried to the key that rotates it; ``None`` for any other
            key. Never holds a colon, so it never reads as ``user:<id>``.
    """

    key_id: ApiKeyId
    owner: Caller
    name: str
    environment: str
    expires_at: datetime
    secret_hash: str = field(repr=False)
    legacy_owner: str | None = None

    def __post_init__(self) -> None:
        """Reject a legacy owner that is blank or holds a colon."""
        if self.legacy_owner is not None and (not self.legacy_owner or ":" in self.legacy_owner):
            raise ValueError("a legacy owner must be non-empty and hold no colon")


@dataclass(frozen=True)
class KeyRevocation:
    """A key to revoke.

    Attributes:
        tenant_id: Tenant of the key's owner.
        key_id: Key to revoke.
        reason: Why the key is revoked; stored with the key, never in the audit row.
    """

    tenant_id: TenantId
    key_id: ApiKeyId
    reason: str


@dataclass(frozen=True)
class KeyRotation:
    """A key to replace by a new one after a grace period.

    Attributes:
        tenant_id: Tenant of the key's owner.
        old_key_id: Key to retire.
        new_key: Key that replaces it.
        grace_ends_at: When the old key stops being valid, timezone-aware UTC.
    """

    tenant_id: TenantId
    old_key_id: ApiKeyId
    new_key: KeyIssue
    grace_ends_at: datetime

    def __post_init__(self) -> None:
        """Reject a new key whose owner is in another tenant."""
        if self.tenant_id != self.new_key.owner.tenant_id:
            raise ValueError("the new key must belong to the rotation's tenant")


@dataclass(frozen=True)
class TenantBootstrap:
    """The first admin of a tenant: a user, a group, an admin grant and a key.

    Attributes:
        user: First user.
        group: Admin group the user joins.
        grant: Admin grant of the group on the whole tenant.
        key: Key issued to the user.
    """

    user: NewUser
    group: NewGroup
    grant: NewGrant
    key: KeyIssue

    def __post_init__(self) -> None:
        """Reject parts of several tenants, or a grant and key that do not fit the user and group."""
        tenants = {
            self.user.tenant_id,
            self.group.tenant_id,
            self.grant.grant.target.tenant_id,
            self.key.owner.tenant_id,
        }
        if len(tenants) != 1:
            raise ValueError("every part of a bootstrap must belong to one tenant")
        grant = self.grant.grant
        if grant.group_id != self.group.group_id:
            raise ValueError("the bootstrap grant must name the bootstrap group")
        if grant.role is not GrantRole.ADMIN or grant.target.project_id is not None:
            raise ValueError("the bootstrap grant must be an admin grant on the whole tenant")
        owner = self.key.owner
        if owner.kind is not CallerKind.USER or owner.id != self.user.user_id:
            raise ValueError("the bootstrap key must belong to the bootstrap user")


AccessChange = (
    NewUser
    | NewGroup
    | NewMembership
    | MembershipRemoval
    | GroupDeletion
    | NewGrant
    | GrantRevocation
    | KeyIssue
    | KeyRevocation
    | KeyRotation
    | TenantBootstrap
)


def tenant_of(change: AccessChange) -> TenantId:
    """Return the tenant a change belongs to.

    Args:
        change: Any access change; its parts all name one tenant.

    Returns:
        The tenant of the change.
    """
    match change:
        case (
            NewUser()
            | NewGroup()
            | NewMembership()
            | MembershipRemoval()
            | GroupDeletion()
            | GrantRevocation()
            | KeyRevocation()
            | KeyRotation()
        ):
            return change.tenant_id
        case NewGrant():
            return change.grant.target.tenant_id
        case KeyIssue():
            return change.owner.tenant_id
        case TenantBootstrap():
            return change.user.tenant_id
        case _:
            assert_never(change)


def require_current_admin(
    actor: AuditActor, key: LoadedKey | None, target: ResourceRef, now: datetime
) -> tuple[Grant, ...]:
    """Refuse a change whose actor no longer has what the admin service saw it had.

    A store calls this inside the change's transaction, once earlier changes of the tenant
    are visible. Without it, access taken away after the service read the actor's grants
    would not stop the change, and a removed admin could add itself back.

    Args:
        actor: Who makes the change, acting with a key.
        key: The actor's key with its owner's grants, read in the change's transaction;
            ``None`` when no such key is stored.
        target: Tenant, project or source the actor must hold an admin grant on.
        now: The time once every wait of the change is over, timezone-aware UTC.

    Returns:
        The actor's grants, for ``require_reach``.

    Raises:
        HarborAuthError: The key is gone, revoked, expired or not the actor's; or, with
            ``forbidden`` set, no admin grant covers ``target`` any more.
    """
    if (
        key is None
        or key.caller.principal_id != actor.principal_id
        or key.revoked_at is not None
        or key.expires_at <= now
    ):
        raise HarborAuthError(INVALID_KEY_MESSAGE)
    if not any(
        grant.role is GrantRole.ADMIN and covers(grant.target, target) for grant in key.grants
    ):
        raise HarborAuthError(FORBIDDEN_MESSAGE, forbidden=True)
    return key.grants


def require_reach(actor_grants: Sequence[Grant], held: Sequence[Grant]) -> None:
    """Refuse a principal that holds an ALL grant, unless the actor is an ALL admin.

    A store calls this where it calls ``require_current_admin``, for the group or key owner
    the change names. Without it, an ALL admin that was just removed but still administers
    its own tenant could join the ALL group again.

    Args:
        actor_grants: The actor's grants, as ``require_current_admin`` returned them.
        held: The grants of the group or key owner the change names.

    Raises:
        HarborNotFoundError: The principal is out of the actor's reach; the same error as
            for one that does not exist.
    """
    all_admin = any(
        grant.role is GrantRole.ADMIN and grant.target.all_tenants for grant in actor_grants
    )
    if not all_admin and any(grant.target.all_tenants for grant in held):
        raise HarborNotFoundError(NOT_FOUND_MESSAGE)


@dataclass(frozen=True)
class UserRecord:
    """A stored user.

    Attributes:
        user_id: Identifier of the user.
        tenant_id: Tenant the user belongs to.
        email: Normalized email.
        display_name: Name shown in admin listings.
    """

    user_id: UserId
    tenant_id: TenantId
    email: str
    display_name: str


@dataclass(frozen=True)
class GroupRecord:
    """A stored group.

    Attributes:
        group_id: Identifier of the group.
        tenant_id: Tenant the group belongs to.
        name: Name of the group.
    """

    group_id: GroupId
    tenant_id: TenantId
    name: str


@dataclass(frozen=True)
class KeyRecord:
    """A stored key without its secret.

    Attributes:
        key_id: Public identifier of the key.
        owner: Person or service group the key acts for.
        name: Label chosen by the admin.
        environment: Environment the key was issued for.
        created_at: When the key was stored, timezone-aware UTC.
        expires_at: When the key stops being valid, timezone-aware UTC.
        revoked_at: When the key was revoked, or ``None`` while it is not.
        legacy_owner: Old owner a key moved from an earlier release acts for, such as
            ``user-alex``; ``None`` for any other key.
    """

    key_id: ApiKeyId
    owner: Caller
    name: str
    environment: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    legacy_owner: str | None = None


@dataclass(frozen=True)
class IssuedKey:
    """A new key as shown once to its admin.

    Attributes:
        key_id: Public identifier of the key.
        owner: Person or service group the key acts for.
        name: Label chosen by the admin.
        expires_at: When the key stops being valid, timezone-aware UTC.
        raw_key: The whole key; never shown in ``repr`` and never stored.
    """

    key_id: ApiKeyId
    owner: Caller
    name: str
    expires_at: datetime
    raw_key: str = field(repr=False)


@dataclass(frozen=True)
class AccessExplanation:
    """Why a caller may or may not read a document.

    Attributes:
        allowed: The caller may read the document.
        grant_id: Grant that allows it, or ``None`` when refused.
        reason: Why it was refused, or ``None`` when allowed.
        labels: Tenant, project and source of the document.
    """

    allowed: bool
    grant_id: GrantId | None
    reason: DenyReason | None
    labels: SourceLabels


@dataclass(frozen=True)
class AdminPage[T]:
    """One page of an admin listing.

    Attributes:
        items: Items of the page, ordered by ID ascending.
        next_cursor: ID of the last item when more follow, else ``None``.
    """

    items: tuple[T, ...]
    next_cursor: str | None
