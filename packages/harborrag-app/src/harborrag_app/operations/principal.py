"""Authenticated principal and the RBAC role ladder.

Role itself is owned by ``harborrag_core.domain.member``, the single source of truth shared
with the members table. This module only adds ordering. Over HTTP the principal is built
from a verified API key by ``principal_for``. Nothing here reads a request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import assert_never

from harborrag_app.operations.contract import LEGACY_ROLE
from harborrag_core.domain.identity import DEFAULT_USER
from harborrag_core.domain.member import Role, ensure_role
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.grants import (
    ROLE_RANK,
    CallerAccess,
    CallerKind,
    GrantRole,
    ResourceRef,
    covers,
)


@dataclass(slots=True, frozen=True)
class Principal:
    """Who is calling: auth subject, effective role, and how they proved it.

    Attributes:
        subject: Authenticated subject of the credential.
        role: Effective role after the credential's role is applied.
        tenant_ids: Tenants the credential may act in, each named. No value stands for
            every tenant.
        token_kind: Credential kind: ``api_key`` for a HarborRAG key, the only HTTP
            credential, and ``cli`` for the local operator.
        user_id: Trusted end user behind the credential; callers without one, such as
            the local CLI operator, keep the default.
        name: Display name of the caller, empty when unknown.
    """

    subject: str
    role: Role
    tenant_ids: frozenset[str]
    token_kind: str = "api_key"
    user_id: str = DEFAULT_USER
    name: str = ""

    def __post_init__(self) -> None:
        """Reject a blank user ID."""
        if not self.user_id or not self.user_id.strip():
            raise ValueError("principal user_id must not be blank")

    @property
    def kind(self) -> str:
        """``api_key`` for an API key, ``user`` for every other credential."""
        return "api_key" if self.token_kind == "api_key" else "user"

    def can_access_tenant(self, tenant_id: str) -> bool:
        """Return whether ``tenant_id`` is one of the tenants the principal names."""
        return tenant_id in self.tenant_ids


def authorize_role(principal: Principal, minimum: Role) -> None:
    """Reject a principal below the minimum role.

    Args:
        principal: The verified caller.
        minimum: The lowest role allowed.

    Raises:
        HarborAuthError: The principal's role is below ``minimum``.
    """
    ensure_role(principal.role, minimum)


def principal_for(access: CallerAccess, tenant_id: TenantId) -> Principal:
    """Build the principal the operations' role checks read, from a verified key.

    The role is the highest one among the grants that cover the whole tenant, on the
    legacy ladder. Project and source grants do not count, so a caller with none of
    those tenant-wide grants is a reader. A personal key's user is its user ID, and a
    service key acts as its group. A key moved from an earlier release acts for its old
    owner, as it does over MCP, so it still reaches the sessions it started.

    Args:
        access: The caller and grants the key resolved to.
        tenant_id: The tenant the key check chose for the request.

    Returns:
        A principal of that one tenant.
    """
    caller = access.caller
    tenant = ResourceRef(tenant_id)
    role = max(
        (grant.role for grant in access.grants if covers(grant.target, tenant)),
        key=ROLE_RANK.__getitem__,
        default=GrantRole.READER,
    )
    match caller.kind:
        case CallerKind.USER:
            user_id = str(caller.id)
        case CallerKind.SERVICE:
            user_id = caller.principal_id
        case _:
            assert_never(caller.kind)
    return Principal(
        subject=caller.principal_id,
        role=LEGACY_ROLE[role],
        tenant_ids=frozenset({tenant_id}),
        token_kind="api_key",
        user_id=access.legacy_owner or user_id,
    )
