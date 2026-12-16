"""What a key says about its caller, as HTTP ``/v1/me`` and the MCP ``whoami`` tool return it.

Both transports return ``CallerSummary`` unchanged. It carries IDs only: no name, email, key
secret or hash.
"""

from __future__ import annotations

from enum import StrEnum

from harborrag_core.base import StrictModel
from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    TenantRequiredError,
)
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
)
from harborrag_core.security.grants import ROLE_RANK, CallerAccess, CallerKind, Grant, GrantRole


class AccessOutcome(StrEnum):
    """How an access check ended; every refusal an HTTP or MCP caller sees is one of these."""

    ALLOWED = "allowed"
    UNAUTHENTICATED = "unauthenticated"
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"
    UNAVAILABLE = "unavailable"
    TENANT_REQUIRED = "tenant_required"


def access_outcome(error: BaseException) -> AccessOutcome | None:
    """Read an access refusal off ``error``.

    Args:
        error: Error raised while resolving or checking a caller.

    Returns:
        The outcome, or ``None`` when ``error`` is not an access error. That includes the base
        ``HarborUnavailableError``, so a backend outage is not reported as a permission outage.
    """
    match error:
        case HarborAuthError(forbidden=True) | GraphSearchClosedError():
            return AccessOutcome.FORBIDDEN
        case HarborAuthError():
            return AccessOutcome.UNAUTHENTICATED
        case HarborNotFoundError():
            return AccessOutcome.NOT_FOUND
        case HarborAuthorizationUnavailableError():
            return AccessOutcome.UNAVAILABLE
        case TenantRequiredError():
            return AccessOutcome.TENANT_REQUIRED
        case _:
            return None


class GrantSummary(StrictModel):
    """One role a group of the caller holds on its target.

    Attributes:
        grant_id: Identifier of the grant.
        group_id: Group that holds the role.
        tenant_id: Tenant the target sits in.
        project_id: Target project, or ``None`` for the whole tenant.
        source_id: Target source, or ``None`` for the whole tenant or project.
        all_tenants: The grant spans every tenant.
        role: Role the group holds.
    """

    grant_id: GrantId
    group_id: GroupId
    tenant_id: TenantId
    project_id: ProjectId | None
    source_id: SourceId | None
    all_tenants: bool
    role: GrantRole

    @classmethod
    def from_grant(cls, grant: Grant) -> GrantSummary:
        """Describe ``grant`` with its target flattened."""
        target = grant.target
        return cls(
            grant_id=grant.grant_id,
            group_id=grant.group_id,
            tenant_id=target.tenant_id,
            project_id=target.project_id,
            source_id=target.source_id,
            all_tenants=target.all_tenants,
            role=grant.role,
        )


class CallerSummary(StrictModel):
    """The caller behind a key, its groups, their grants and its highest role.

    Attributes:
        principal_id: The caller as ``user:<id>`` or ``group:<id>``.
        caller_kind: Whether the key acts for a person or a service group.
        user_id: The person, or ``None`` for a service key.
        key_id: The key that authenticated the request.
        tenant_id: The caller's own tenant.
        group_ids: Groups of the caller, sorted.
        grants: Grants of those groups, sorted by grant ID.
        role: Highest role among the grants, or ``None`` without grants.
        legacy_owner: Old owner, such as ``user-alex``, a key moved from an earlier release
            acts for in conversations; ``None`` for every other key.
    """

    principal_id: str
    caller_kind: CallerKind
    user_id: UserId | None
    key_id: ApiKeyId
    tenant_id: TenantId
    group_ids: tuple[GroupId, ...]
    grants: tuple[GrantSummary, ...]
    role: GrantRole | None
    legacy_owner: str | None = None

    @classmethod
    def from_access(cls, access: CallerAccess) -> CallerSummary:
        """Describe a caller whose key was verified."""
        caller = access.caller
        grants = tuple(
            GrantSummary.from_grant(grant)
            for grant in sorted(access.grants, key=lambda grant: grant.grant_id)
        )
        return cls(
            principal_id=caller.principal_id,
            caller_kind=caller.kind,
            user_id=UserId(caller.id) if caller.kind is CallerKind.USER else None,
            key_id=access.key_id,
            tenant_id=caller.tenant_id,
            group_ids=tuple(sorted(access.group_ids)),
            grants=grants,
            role=max((grant.role for grant in grants), key=ROLE_RANK.__getitem__, default=None),
            legacy_owner=access.legacy_owner,
        )
