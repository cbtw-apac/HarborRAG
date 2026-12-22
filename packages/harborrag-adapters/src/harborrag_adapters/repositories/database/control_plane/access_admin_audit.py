"""The ``acl_audit_log`` row of each access change.

Details hold IDs and the grant role only: never an email, a display name, a secret hash or
a revocation reason. They match the in-memory store's audit entries key for key.
"""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple, assert_never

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
    tenant_of,
)


class _Audited(NamedTuple):
    """What an audit row says about a change: the action, its target and the details."""

    action: AuditAction
    target_kind: str
    target_id: str
    details: dict[str, object]


def audit_row(
    change: AccessChange, actor: AuditActor, at: datetime, *, held_by: str | None = None
) -> dict[str, object]:
    """Return the ``acl_audit_log`` columns for one applied change.

    Args:
        change: The change that was applied.
        actor: Who made it.
        at: When it happened, timezone-aware UTC.
        held_by: For a revoked grant, the group that held it; for a revoked key, the
            ``user:<id>`` or ``group:<id>`` that owned it. Both come from the stored row.

    Returns:
        Column name to value, without ``audit_id``, which the database assigns.
    """
    audited = _audited(change, held_by)
    return {
        "occurred_at": at,
        "tenant_id": tenant_of(change),
        "actor": actor.principal_id,
        "actor_key_id": actor.key_id,
        "action": audited.action.value,
        "target_kind": audited.target_kind,
        "target_id": audited.target_id,
        "details": audited.details,
    }


def _audited(change: AccessChange, held_by: str | None) -> _Audited:
    match change:
        case NewUser() | NewGroup() | NewMembership() | MembershipRemoval() | GroupDeletion():
            return _people_audited(change)
        case NewGrant() | GrantRevocation():
            return _grant_audited(change, held_by)
        case KeyIssue() | KeyRevocation() | KeyRotation():
            return _key_audited(change, held_by)
        case TenantBootstrap():
            return _Audited(
                AuditAction.TENANT_BOOTSTRAPPED,
                "tenant",
                change.user.tenant_id,
                {
                    "user_id": change.user.user_id,
                    "group_id": change.group.group_id,
                    "grant_id": change.grant.grant.grant_id,
                    "key_id": change.key.key_id,
                },
            )
        case _:
            assert_never(change)


def _people_audited(
    change: NewUser | NewGroup | NewMembership | MembershipRemoval | GroupDeletion,
) -> _Audited:
    match change:
        case NewUser():
            return _Audited(AuditAction.USER_ADDED, "user", change.user_id, {})
        case NewGroup():
            return _Audited(AuditAction.GROUP_CREATED, "group", change.group_id, {})
        case NewMembership():
            return _Audited(
                AuditAction.MEMBER_ADDED,
                "membership",
                f"{change.group_id}:{change.user_id}",
                {"group_id": change.group_id, "user_id": change.user_id},
            )
        case MembershipRemoval():
            return _Audited(
                AuditAction.MEMBER_REMOVED,
                "membership",
                f"{change.group_id}:{change.user_id}",
                {"group_id": change.group_id, "user_id": change.user_id},
            )
        case GroupDeletion():
            return _Audited(AuditAction.GROUP_DELETED, "group", change.group_id, {})
        case _:
            assert_never(change)


def _grant_audited(change: NewGrant | GrantRevocation, held_by: str | None) -> _Audited:
    match change:
        case NewGrant():
            grant = change.grant
            return _Audited(
                AuditAction.GRANT_ADDED,
                "grant",
                grant.grant_id,
                {
                    "group_id": grant.group_id,
                    "project_id": grant.target.project_id,
                    "source_id": grant.target.source_id,
                    "role": grant.role.value,
                },
            )
        case GrantRevocation():
            return _Audited(
                AuditAction.GRANT_REVOKED, "grant", change.grant_id, {"group_id": held_by}
            )
        case _:
            assert_never(change)


def _key_audited(change: KeyIssue | KeyRevocation | KeyRotation, held_by: str | None) -> _Audited:
    match change:
        case KeyIssue():
            return _Audited(
                AuditAction.KEY_ISSUED, "key", change.key_id, {"owner": change.owner.principal_id}
            )
        case KeyRevocation():
            return _Audited(AuditAction.KEY_REVOKED, "key", change.key_id, {"owner": held_by})
        case KeyRotation():
            return _Audited(
                AuditAction.KEY_ROTATED,
                "key",
                change.old_key_id,
                {"old_key_id": change.old_key_id, "new_key_id": change.new_key.key_id},
            )
        case _:
            assert_never(change)
