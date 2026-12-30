"""Who the CLI acts as in local mode: ``cli:<os-user>``, an owner of the chosen tenant.

Local mode runs the operations in this process, so the OS user stands in for a verified
credential. That subject is what writes record in ``created_by``, ``updated_by`` and
``triggered_by``. The principal holds only the tenant the command acts in, so a scope moved
to another tenant is not found. Searches and chat read as the local operator, a reader of
that whole tenant. Only the CLI builds that operator, and HTTP never falls back to it.

Start from: cli_scope.
"""

from __future__ import annotations

import getpass
import os
from datetime import timedelta

from harborrag_app.operations.principal import Principal
from harborrag_app.operations.scope import Scope
from harborrag_core.base import utc_now
from harborrag_core.schemas.ids import (
    LOCAL_OPERATOR_GROUP,
    ApiKeyId,
    GroupId,
    TenantId,
    new_grant_id,
)
from harborrag_core.security.grants import (
    Caller,
    CallerAccess,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
)

LOCAL_OPERATOR_KEY = ApiKeyId("local-operator")
"""The key ID the local operator carries in place of a presented key."""

LOCAL_OPERATOR_LIFETIME = timedelta(hours=1)
"""How long one command's local operator stays valid."""


def cli_principal(tenant_id: str) -> Principal:
    """Return ``cli:<os-user>`` with the ``owner`` role in ``tenant_id`` and no other tenant.

    Args:
        tenant_id: Tenant the command acts in.

    Returns:
        The local principal, holding that one tenant.
    """
    return Principal(
        subject=f"cli:{os_user_name()}",
        role="owner",
        tenant_ids=frozenset({tenant_id}),
        token_kind="cli",
    )


def os_user_name() -> str:
    """Return the OS user's name, or ``uid-<number>`` for a user that has none.

    A container that runs as an arbitrary user ID has no passwd entry. Looking its name
    up raises ``KeyError`` on Python 3.12 and ``OSError`` from 3.13.
    """
    try:
        return getpass.getuser()
    except (ImportError, KeyError, OSError):
        return f"uid-{os.getuid()}" if hasattr(os, "getuid") else "unknown"


def local_operator_access(tenant_id: str) -> CallerAccess:
    """Return the local operator: a service caller that reads the whole of ``tenant_id``.

    Only searches and chat read its one reader grant. Management commands keep checking
    ``cli_principal``'s role.

    Args:
        tenant_id: Tenant the command acts in.

    Returns:
        The caller in its reserved group, with one reader grant on the tenant, valid for
        ``LOCAL_OPERATOR_LIFETIME``.
    """
    tenant = TenantId(tenant_id)
    group = GroupId(LOCAL_OPERATOR_GROUP)
    return CallerAccess(
        caller=Caller(CallerKind.SERVICE, group, tenant),
        key_id=LOCAL_OPERATOR_KEY,
        group_ids=frozenset({group}),
        grants=(Grant(new_grant_id(), group, ResourceRef(tenant), GrantRole.READER),),
        key_expires_at=utc_now() + LOCAL_OPERATOR_LIFETIME,
    )


def cli_scope(tenant_id: str) -> Scope:
    """Return the local-mode principal acting in ``tenant_id``, reading as the local operator."""
    return Scope(cli_principal(tenant_id), tenant_id, access=local_operator_access(tenant_id))
