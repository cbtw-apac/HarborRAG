"""Admin half of the in-memory access store: ``apply``, the finders and the listings.

Every change is checked in full before anything is written, so a refused change leaves the
data and the audit list as they were. Audit entries hold IDs and the grant role.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import NamedTuple, assert_never

from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthorizationUnavailableError,
    HarborInUseError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.ports.access import AccessAdminStore, LoadedKey
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
)
from harborrag_core.security.access_admin import (
    LAST_ADMIN_MESSAGE,
    SHORTEST_KEY_LIFE,
    AccessChange,
    AdminPage,
    AuditAction,
    AuditActor,
    GrantRevocation,
    GroupDeletion,
    GroupRecord,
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
    UserRecord,
    require_current_admin,
    require_reach,
    tenant_of,
)
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef

_AdminMembership = tuple[GroupId, UserId]
"""A tenant admin group and one of its members."""


@dataclass(frozen=True)
class AuditEntry:
    """One row of the audit list, with the columns of ``acl_audit_log``.

    Attributes:
        occurred_at: When the change happened.
        tenant_id: Tenant of the change.
        actor: ``user:<id>``, ``group:<id>`` or ``system:<name>``.
        actor_key_id: Key the actor used, or ``None`` for a system actor.
        action: What the change was.
        target_kind: Kind of the changed item, such as ``user`` or ``grant``.
        target_id: ID of the changed item.
        details: IDs and the grant role, never an email, a display name, a secret or a reason.
    """

    occurred_at: datetime
    tenant_id: TenantId
    actor: str
    actor_key_id: ApiKeyId | None
    action: AuditAction
    target_kind: str
    target_id: str
    details: Mapping[str, object]


@dataclass(frozen=True)
class StoredKey:
    """A key row, with its hash and revocation reason that no listing shows.

    Attributes:
        key_id: Public identifier of the key.
        secret_hash: SHA-256 of the whole key.
        environment: Environment the key was issued for.
        caller: Person or service group the key acts for.
        name: Label chosen by the admin.
        created_at: When the key was stored.
        expires_at: When the key stops being valid.
        revoked_at: When the key was revoked, or ``None``.
        revocation_reason: Why it was revoked, kept only here.
        legacy_owner: Old owner of a key moved from an earlier release, or ``None``.
    """

    key_id: ApiKeyId
    secret_hash: str
    environment: str
    caller: Caller
    name: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    revocation_reason: str | None = None
    legacy_owner: str | None = None


@dataclass(frozen=True)
class _Stamp:
    """Who changed the store and when, written into each audit entry."""

    actor: AuditActor
    at: datetime


class _Target(NamedTuple):
    """The kind and ID of the item an audit entry is about."""

    kind: str
    id: str


def _page[T](
    items: Iterable[T], key: Callable[[T], str], *, limit: int, after: str | None
) -> AdminPage[T]:
    """Return the ``limit`` items after ``after`` by ``key`` ascending, with a cursor if more follow."""
    ordered = sorted(items, key=key)
    if after is not None:
        ordered = [item for item in ordered if key(item) > after]
    window = ordered[:limit]
    more = len(ordered) > limit
    return AdminPage(items=tuple(window), next_cursor=key(window[-1]) if more else None)


def _group(tenant_id: TenantId, group_id: GroupId) -> Caller:
    """Return a group as the principal a service key of it acts as."""
    return Caller(CallerKind.SERVICE, group_id, tenant_id)


def _not_found() -> HarborNotFoundError:
    return HarborNotFoundError("not found")


def _unknown(message: str, field: str) -> UnknownReferenceError:
    return UnknownReferenceError(message, details={"field": field})


def _same_target(left: ResourceRef, right: ResourceRef) -> bool:
    """Tell whether two grant targets are the same row target; ``all_tenants`` is ignored."""
    return (left.tenant_id, left.project_id, left.source_id) == (
        right.tenant_id,
        right.project_id,
        right.source_id,
    )


def _is_tenant_admin_grant(grant: Grant, tenant_id: TenantId) -> bool:
    """Tell whether a grant is ADMIN on the whole tenant, with no project and no source."""
    target = grant.target
    return (
        grant.role is GrantRole.ADMIN
        and target.tenant_id == tenant_id
        and target.project_id is None
        and target.source_id is None
    )


def _last_admin(admins: set[_AdminMembership]) -> HarborInUseError:
    """Return the refusal naming the tenant's admin groups and admins by ID."""
    return HarborInUseError(
        LAST_ADMIN_MESSAGE,
        details={
            "admin_group_ids": sorted({group_id for group_id, _ in admins}),
            "admin_user_ids": sorted({user_id for _, user_id in admins}),
        },
    )


class InMemoryAccessAdmin(AccessAdminStore):
    """Admin store over state that ``InMemoryAccessStore`` creates.

    Attributes:
        fail: When true, every method counts the call and raises
            ``HarborAuthorizationUnavailableError``.
        calls: Number of calls per method name.
        audit: One entry per applied change, oldest first.
    """

    fail: bool
    calls: Counter[str]
    audit: list[AuditEntry]
    _memberships: dict[UserId, frozenset[GroupId]]
    _grants: list[Grant]
    _keys: dict[ApiKeyId, StoredKey]
    _tenants: set[TenantId]
    _projects: dict[ProjectId, TenantId]
    _sources: dict[SourceId, ResourceRef]
    _user_records: dict[UserId, UserRecord]
    _group_records: dict[GroupId, GroupRecord]

    def _loaded_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        """Return the key with its owner's grants, or ``None``; the subclass holds the data."""
        raise NotImplementedError

    def _grants_of(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        """Return the caller's groups and their grants; the subclass holds the data."""
        raise NotImplementedError

    def _enter(self, method: str) -> None:
        self.calls[method] += 1
        if self.fail:
            raise HarborAuthorizationUnavailableError("permission store unavailable")

    async def apply(self, change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        """Apply one change and append its audit entry, or change nothing and raise.

        Every change but a bootstrap first needs its tenant to have a row. A member removal
        or grant revocation that would take the tenant's last admins away is refused.
        """
        self._enter("apply")
        stamp = _Stamp(actor, at)
        if not isinstance(change, TenantBootstrap):
            self._check_tenant(tenant_of(change))
            self._check_actor(change, stamp)
        match change:
            case NewUser() | NewGroup() | NewMembership() | MembershipRemoval() | GroupDeletion():
                self._apply_people(change, stamp)
            case NewGrant() | GrantRevocation():
                self._apply_grant(change, stamp)
            case KeyIssue() | KeyRevocation() | KeyRotation():
                return self._apply_key(change, stamp)
            case TenantBootstrap():
                self._bootstrap(change, stamp)
            case _:
                assert_never(change)
        return True

    async def find_grant(self, tenant_id: TenantId, grant_id: GrantId) -> Grant | None:
        """Return the tenant's grant with this ID, or ``None``."""
        self._enter("find_grant")
        return self._grant_in(tenant_id, grant_id)

    async def find_key(self, tenant_id: TenantId, key_id: ApiKeyId) -> KeyRecord | None:
        """Return the tenant's key with this ID, or ``None``."""
        self._enter("find_key")
        stored = self._key_in(tenant_id, key_id)
        return None if stored is None else self._key_record(stored)

    async def has_user(self, tenant_id: TenantId, user_id: UserId) -> bool:
        """Tell whether the tenant has this user."""
        self._enter("has_user")
        return self._user_in(tenant_id, user_id) is not None

    async def find_user_by_email(self, tenant_id: TenantId, email: str) -> UserRecord | None:
        """Return the tenant's user whose email, lowercased, is ``email``, or ``None``."""
        self._enter("find_user_by_email")
        return next(
            (
                user
                for user in self._user_records.values()
                if user.tenant_id == tenant_id and user.email.lower() == email
            ),
            None,
        )

    async def list_users(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[UserRecord]:
        """List the tenant's users by ID."""
        self._enter("list_users")
        users = (user for user in self._user_records.values() if user.tenant_id == tenant_id)
        return _page(users, lambda user: user.user_id, limit=limit, after=after)

    async def list_groups(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[GroupRecord]:
        """List the tenant's groups by ID."""
        self._enter("list_groups")
        groups = (group for group in self._group_records.values() if group.tenant_id == tenant_id)
        return _page(groups, lambda group: group.group_id, limit=limit, after=after)

    async def list_members(
        self, tenant_id: TenantId, group_id: GroupId, *, limit: int, after: str | None
    ) -> AdminPage[UserRecord]:
        """List the users of a group of the tenant by user ID."""
        self._enter("list_members")
        if self._group_in(tenant_id, group_id) is None:
            raise _not_found()
        members = (
            self._user_records[user_id]
            for user_id, groups in self._memberships.items()
            if group_id in groups
        )
        return _page(members, lambda user: user.user_id, limit=limit, after=after)

    async def list_grants(
        self, tenant_id: TenantId, *, group_id: GroupId | None, limit: int, after: str | None
    ) -> AdminPage[Grant]:
        """List the tenant's grants by grant ID, optionally only those of one group."""
        self._enter("list_grants")
        grants = (
            grant
            for grant in self._grants
            if grant.target.tenant_id == tenant_id and group_id in (None, grant.group_id)
        )
        return _page(grants, lambda grant: grant.grant_id, limit=limit, after=after)

    async def list_keys(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[KeyRecord]:
        """List the tenant's keys, without secrets, by key ID."""
        self._enter("list_keys")
        keys = (
            self._key_record(stored)
            for stored in self._keys.values()
            if stored.caller.tenant_id == tenant_id
        )
        return _page(keys, lambda key: key.key_id, limit=limit, after=after)

    async def grants_naming(
        self, tenant_id: TenantId, *, project_id: ProjectId, source_id: SourceId | None = None
    ) -> tuple[GrantId, ...]:
        """List the tenant's grants on the source, or on the project and its sources, by ID."""
        self._enter("grants_naming")
        return tuple(
            sorted(
                grant.grant_id
                for grant in self._grants
                if grant.target.tenant_id == tenant_id
                and grant.target.project_id == project_id
                and (source_id is None or grant.target.source_id == source_id)
            )
        )

    def _apply_people(
        self,
        change: NewUser | NewGroup | NewMembership | MembershipRemoval | GroupDeletion,
        stamp: _Stamp,
    ) -> None:
        match change:
            case NewUser():
                self._check_user_is_new(change)
                self._store_user(change)
                self._audit(
                    stamp, change.tenant_id, AuditAction.USER_ADDED, _Target("user", change.user_id)
                )
            case NewGroup():
                self._check_group_is_new(change)
                self._store_group(change)
                self._audit(
                    stamp,
                    change.tenant_id,
                    AuditAction.GROUP_CREATED,
                    _Target("group", change.group_id),
                )
            case NewMembership():
                self._add_member(change, stamp)
            case MembershipRemoval():
                self._remove_member(change, stamp)
            case GroupDeletion():
                self._delete_group(change, stamp)
            case _:
                assert_never(change)

    def _apply_grant(self, change: NewGrant | GrantRevocation, stamp: _Stamp) -> None:
        match change:
            case NewGrant():
                self._add_grant(change.grant, stamp)
            case GrantRevocation():
                grant = self._grant_in(change.tenant_id, change.grant_id)
                if grant is None:
                    raise _not_found()
                admins = self._tenant_admins(change.tenant_id)
                if admins and not self._tenant_admins(
                    change.tenant_id, without_grant=grant.grant_id
                ):
                    raise _last_admin(admins)
                self._grants.remove(grant)
                self._audit(
                    stamp,
                    change.tenant_id,
                    AuditAction.GRANT_REVOKED,
                    _Target("grant", grant.grant_id),
                    {"group_id": grant.group_id},
                )
            case _:
                assert_never(change)

    def _apply_key(self, change: KeyIssue | KeyRevocation | KeyRotation, stamp: _Stamp) -> bool:
        match change:
            case KeyIssue():
                self._check_owner(change.owner)
                self._check_key_is_new(change)
                self._store_key(change, stamp.at)
                self._audit(
                    stamp,
                    change.owner.tenant_id,
                    AuditAction.KEY_ISSUED,
                    _Target("key", change.key_id),
                    {"owner": change.owner.principal_id},
                )
            case KeyRevocation():
                return self._revoke_key(change, stamp)
            case KeyRotation():
                self._rotate_key(change, stamp)
            case _:
                assert_never(change)
        return True

    def _bootstrap(self, change: TenantBootstrap, stamp: _Stamp) -> None:
        tenant_id = change.user.tenant_id
        existing = [
            grant.grant_id
            for grant in self._grants
            if grant.role is GrantRole.ADMIN
            and grant.target.tenant_id == tenant_id
            and grant.target.project_id is None
        ]
        if existing:
            raise HarborAlreadyExistsError("tenant already bootstrapped", existing_id=min(existing))
        self._check_user_is_new(change.user)
        self._check_group_is_new(change.group)
        self._check_grant_id_is_new(change.grant.grant)
        self._check_key_is_new(change.key)
        self._tenants.add(tenant_id)
        self._store_user(change.user)
        self._store_group(change.group)
        self._memberships[change.user.user_id] = frozenset({change.group.group_id})
        self._grants.append(change.grant.grant)
        self._store_key(change.key, stamp.at)
        self._audit(
            stamp,
            tenant_id,
            AuditAction.TENANT_BOOTSTRAPPED,
            _Target("tenant", tenant_id),
            {
                "user_id": change.user.user_id,
                "group_id": change.group.group_id,
                "grant_id": change.grant.grant.grant_id,
                "key_id": change.key.key_id,
            },
        )

    def _add_member(self, change: NewMembership, stamp: _Stamp) -> None:
        self._check_group(change.tenant_id, change.group_id)
        self._check_user(change.tenant_id, change.user_id)
        membership = f"{change.group_id}:{change.user_id}"
        if change.group_id in self._memberships[change.user_id]:
            raise HarborAlreadyExistsError("membership already exists", existing_id=membership)
        self._memberships[change.user_id] |= {change.group_id}
        self._audit(
            stamp,
            change.tenant_id,
            AuditAction.MEMBER_ADDED,
            _Target("membership", membership),
            {"group_id": change.group_id, "user_id": change.user_id},
        )

    def _check_membership(self, tenant_id: TenantId, user_id: UserId, group_id: GroupId) -> None:
        user = self._user_in(tenant_id, user_id)
        group = self._group_in(tenant_id, group_id)
        if user is None or group is None or group_id not in self._memberships[user.user_id]:
            raise _not_found()

    def _drop_membership(self, tenant_id: TenantId, user_id: UserId, group_id: GroupId) -> None:
        self._check_membership(tenant_id, user_id, group_id)
        self._memberships[user_id] -= {group_id}

    def _remove_member(self, change: MembershipRemoval, stamp: _Stamp) -> None:
        """Remove a membership unless it is the tenant's last admin membership."""
        self._check_membership(change.tenant_id, change.user_id, change.group_id)
        admins = self._tenant_admins(change.tenant_id)
        removed = (change.group_id, change.user_id)
        if removed in admins and not admins - {removed}:
            raise _last_admin(admins)
        self._drop_membership(change.tenant_id, change.user_id, change.group_id)
        self._audit(
            stamp,
            change.tenant_id,
            AuditAction.MEMBER_REMOVED,
            _Target("membership", f"{change.group_id}:{change.user_id}"),
            {"group_id": change.group_id, "user_id": change.user_id},
        )

    def _delete_group(self, change: GroupDeletion, stamp: _Stamp) -> None:
        if self._group_in(change.tenant_id, change.group_id) is None:
            raise _not_found()
        grant_ids = sorted(g.grant_id for g in self._grants if g.group_id == change.group_id)
        member_ids = sorted(
            u for u, groups in self._memberships.items() if change.group_id in groups
        )
        key_ids = sorted(
            k.key_id
            for k in self._keys.values()
            if k.caller.kind is CallerKind.SERVICE and k.caller.id == change.group_id
        )
        if grant_ids or member_ids or key_ids:
            raise HarborInUseError(
                "group is still in use",
                details={
                    "grant_ids": grant_ids,
                    "member_user_ids": member_ids,
                    "key_ids": key_ids,
                },
            )
        del self._group_records[change.group_id]
        self._audit(
            stamp, change.tenant_id, AuditAction.GROUP_DELETED, _Target("group", change.group_id)
        )

    def _add_grant(self, grant: Grant, stamp: _Stamp) -> None:
        target = grant.target
        self._check_group(target.tenant_id, grant.group_id)
        if (
            target.project_id is not None
            and self._projects.get(target.project_id) != target.tenant_id
        ):
            raise _unknown("project not found in tenant", "project_id")
        if target.source_id is not None:
            source = self._sources.get(target.source_id)
            if source is None or (source.tenant_id, source.project_id) != (
                target.tenant_id,
                target.project_id,
            ):
                raise _unknown("source not found in the project of the tenant", "source_id")
        for held in self._grants:
            if held.group_id == grant.group_id and _same_target(held.target, target):
                raise HarborAlreadyExistsError("grant already exists", existing_id=held.grant_id)
        self._check_grant_id_is_new(grant)
        self._grants.append(grant)
        self._audit(
            stamp,
            target.tenant_id,
            AuditAction.GRANT_ADDED,
            _Target("grant", grant.grant_id),
            {
                "group_id": grant.group_id,
                "project_id": target.project_id,
                "source_id": target.source_id,
                "role": grant.role.value,
            },
        )

    def _revoke_key(self, change: KeyRevocation, stamp: _Stamp) -> bool:
        stored = self._key_in(change.tenant_id, change.key_id)
        if stored is None:
            raise _not_found()
        if stored.revoked_at is not None:
            return False
        self._replace_key(stored.key_id, revoked_at=stamp.at, revocation_reason=change.reason)
        self._audit(
            stamp,
            change.tenant_id,
            AuditAction.KEY_REVOKED,
            _Target("key", stored.key_id),
            {"owner": stored.caller.principal_id},
        )
        return True

    def _rotate_key(self, change: KeyRotation, stamp: _Stamp) -> None:
        old = self._key_in(change.tenant_id, change.old_key_id)
        if old is None or old.revoked_at is not None or old.expires_at <= stamp.at:
            raise _not_found()
        self._check_owner(change.new_key.owner)
        self._check_key_is_new(change.new_key)
        ends_at = max(change.grace_ends_at, old.created_at + SHORTEST_KEY_LIFE)
        self._replace_key(old.key_id, expires_at=min(old.expires_at, ends_at))
        self._store_key(change.new_key, stamp.at)
        self._audit(
            stamp,
            change.tenant_id,
            AuditAction.KEY_ROTATED,
            _Target("key", old.key_id),
            {"old_key_id": old.key_id, "new_key_id": change.new_key.key_id},
        )

    def _check_actor(self, change: AccessChange, stamp: _Stamp) -> None:
        """Refuse an actor without the key, admin grant or reach it needs, as the SQL store does."""
        key_id = stamp.actor.key_id
        if key_id is None:
            return
        target, principal = self._named(change)
        key = self._loaded_key(key_id)
        actor_grants = require_current_admin(stamp.actor, key, target, stamp.at)
        if principal is not None:
            _, held = self._grants_of(principal)
            require_reach(actor_grants, held)

    def _named(self, change: AccessChange) -> tuple[ResourceRef, Caller | None]:
        """Return what the actor must administer, and the group or key owner the change names."""
        tenant_id = tenant_of(change)
        tenant = ResourceRef(tenant_id)
        match change:
            case NewGrant():
                return change.grant.target, _group(tenant_id, change.grant.group_id)
            case GrantRevocation():
                stored = self._grant_in(tenant_id, change.grant_id)
                if stored is None:
                    raise _not_found()
                return stored.target, _group(tenant_id, stored.group_id)
            case NewMembership() | MembershipRemoval() | GroupDeletion():
                return tenant, _group(tenant_id, change.group_id)
            case KeyIssue():
                return tenant, change.owner
            case KeyRevocation() | KeyRotation():
                key_id = change.key_id if isinstance(change, KeyRevocation) else change.old_key_id
                key = self._key_in(tenant_id, key_id)
                if key is None:
                    raise _not_found()
                return tenant, key.caller
            case NewUser() | NewGroup() | TenantBootstrap():
                return tenant, None
            case _:
                assert_never(change)

    def _check_tenant(self, tenant_id: TenantId) -> None:
        if tenant_id not in self._tenants:
            raise _unknown("tenant not found", "tenant_id")

    def _check_group(self, tenant_id: TenantId, group_id: GroupId) -> None:
        if self._group_in(tenant_id, group_id) is None:
            raise _unknown("group not found in tenant", "group_id")

    def _check_user(self, tenant_id: TenantId, user_id: UserId) -> None:
        if self._user_in(tenant_id, user_id) is None:
            raise _unknown("user not found in tenant", "user_id")

    def _check_owner(self, owner: Caller) -> None:
        if owner.kind is CallerKind.USER:
            found = self._user_in(owner.tenant_id, UserId(owner.id)) is not None
        else:
            found = self._group_in(owner.tenant_id, GroupId(owner.id)) is not None
        if not found:
            raise _unknown("key owner not found in tenant", "owner")

    def _check_user_is_new(self, change: NewUser) -> None:
        """Refuse a taken email in the tenant, then an ID taken in any tenant."""
        for user in self._user_records.values():
            if user.tenant_id == change.tenant_id and user.email == change.email:
                raise HarborAlreadyExistsError("email already exists", existing_id=user.user_id)
        if change.user_id in self._user_records:
            raise HarborAlreadyExistsError("user ID already exists", existing_id=change.user_id)

    def _check_group_is_new(self, change: NewGroup) -> None:
        """Refuse a taken name in the tenant, then an ID taken in any tenant."""
        for group in self._group_records.values():
            if group.tenant_id == change.tenant_id and group.name == change.name:
                raise HarborAlreadyExistsError(
                    "group name already exists", existing_id=group.group_id
                )
        if change.group_id in self._group_records:
            raise HarborAlreadyExistsError("group ID already exists", existing_id=change.group_id)

    def _check_grant_id_is_new(self, grant: Grant) -> None:
        """Refuse a grant ID taken in any tenant, as the primary key does."""
        if any(held.grant_id == grant.grant_id for held in self._grants):
            raise HarborAlreadyExistsError("grant ID already exists", existing_id=grant.grant_id)

    def _check_key_is_new(self, issue: KeyIssue) -> None:
        """Refuse a key ID taken in any tenant, as the primary key does."""
        if issue.key_id in self._keys:
            raise HarborAlreadyExistsError("key ID already exists", existing_id=issue.key_id)

    def _store_user(self, change: NewUser) -> None:
        self._user_records[change.user_id] = UserRecord(
            change.user_id, change.tenant_id, change.email, change.display_name
        )
        self._memberships[change.user_id] = frozenset()

    def _store_group(self, change: NewGroup) -> None:
        self._group_records[change.group_id] = GroupRecord(
            change.group_id, change.tenant_id, change.name
        )

    def _store_key(self, issue: KeyIssue, at: datetime) -> None:
        self._keys[issue.key_id] = StoredKey(
            issue.key_id,
            issue.secret_hash,
            issue.environment,
            issue.owner,
            issue.name,
            at,
            issue.expires_at,
            legacy_owner=issue.legacy_owner,
        )

    def _audit(
        self,
        stamp: _Stamp,
        tenant_id: TenantId,
        action: AuditAction,
        target: _Target,
        details: Mapping[str, object] | None = None,
    ) -> None:
        self.audit.append(
            AuditEntry(
                stamp.at,
                tenant_id,
                stamp.actor.principal_id,
                stamp.actor.key_id,
                action,
                target.kind,
                target.id,
                MappingProxyType(dict(details or {})),
            )
        )

    def _tenant_admins(
        self, tenant_id: TenantId, *, without_grant: GrantId | None = None
    ) -> set[_AdminMembership]:
        """Return each membership that makes a user an admin of the whole tenant.

        Args:
            tenant_id: Tenant whose admins to find.
            without_grant: A grant to leave out, as if it were already revoked.

        Returns:
            The group and user of every membership in a group holding an ADMIN grant on
            the whole tenant.
        """
        admin_groups = {
            grant.group_id
            for grant in self._grants
            if grant.grant_id != without_grant and _is_tenant_admin_grant(grant, tenant_id)
        }
        return {
            (group_id, user_id)
            for user_id, groups in self._memberships.items()
            for group_id in groups & admin_groups
        }

    def _user_in(self, tenant_id: TenantId, user_id: UserId) -> UserRecord | None:
        user = self._user_records.get(user_id)
        return user if user is not None and user.tenant_id == tenant_id else None

    def _group_in(self, tenant_id: TenantId, group_id: GroupId) -> GroupRecord | None:
        group = self._group_records.get(group_id)
        return group if group is not None and group.tenant_id == tenant_id else None

    def _grant_in(self, tenant_id: TenantId, grant_id: GrantId) -> Grant | None:
        return next(
            (
                grant
                for grant in self._grants
                if grant.grant_id == grant_id and grant.target.tenant_id == tenant_id
            ),
            None,
        )

    def _key_in(self, tenant_id: TenantId, key_id: ApiKeyId) -> StoredKey | None:
        stored = self._keys.get(key_id)
        return stored if stored is not None and stored.caller.tenant_id == tenant_id else None

    @staticmethod
    def _key_record(stored: StoredKey) -> KeyRecord:
        return KeyRecord(
            stored.key_id,
            stored.caller,
            stored.name,
            stored.environment,
            stored.created_at,
            stored.expires_at,
            stored.revoked_at,
            stored.legacy_owner,
        )

    def _replace_key(
        self,
        key_id: ApiKeyId,
        *,
        expires_at: datetime | None = None,
        revoked_at: datetime | None = None,
        revocation_reason: str | None = None,
    ) -> None:
        stored = self._keys[key_id]
        self._keys[key_id] = replace(
            stored,
            expires_at=stored.expires_at if expires_at is None else expires_at,
            revoked_at=stored.revoked_at if revoked_at is None else revoked_at,
            revocation_reason=(
                stored.revocation_reason if revocation_reason is None else revocation_reason
            ),
        )
