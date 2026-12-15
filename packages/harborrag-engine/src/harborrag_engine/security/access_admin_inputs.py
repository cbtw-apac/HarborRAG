"""Bounds on the arguments of the access admin use cases.

Each check refuses with ``HarborValidationError`` whose ``details["field"]`` names the
argument at fault, before anything is read, delivered or written. No message holds the
refused value.
"""

from __future__ import annotations

import re
from datetime import timedelta

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.domain.validation import require_tenant_id
from harborrag_core.schemas.ids import TenantId, new_group_id, new_user_id
from harborrag_core.security.access_admin import (
    MAX_ADMIN_PAGE_LIMIT,
    MAX_ROTATION_GRACE,
    NewGroup,
    NewUser,
    normalize_email,
)
from harborrag_core.security.context import ALL_TENANTS, PLATFORM_TENANT_ID
from harborrag_core.security.grants import ResourceRef

from .api_key_service import KEY_NAME_RE

ALL_TENANT_GRANT_MESSAGE = "all-tenant grants cannot be created"
OTHER_TENANT_GRANT_MESSAGE = "grants on another tenant cannot be created"
TENANT_ID_MESSAGE = (
    "tenant_id must be 1 to 128 characters without whitespace, and not '*' or the reserved "
    "platform tenant"
)
MAX_REASON_LENGTH = 256
MAX_DISPLAY_NAME_LENGTH = 256
MAX_OPERATOR_LENGTH = 143
"""The 160-character audit actor column minus the 17-character ``system:bootstrap:`` prefix."""
MAX_TENANT_ID_LENGTH = 128
"""The length of every tenant ID column."""


def invalid(field: str, message: str) -> HarborValidationError:
    """Build a validation error that names the argument at fault.

    Args:
        field: Name of the argument.
        message: What the argument must be; never the refused value.

    Returns:
        The error, with ``details["field"]`` set to ``field``.
    """
    return HarborValidationError(message, details={"field": field})


def check_tenant_id(tenant_id: TenantId) -> None:
    """Refuse a tenant ID that the rest of HarborRAG would not accept as one tenant.

    The ID must be 1 to 128 characters with no whitespace anywhere, as every tenant
    column and domain record requires, and must not be ``*``, which reads as every
    tenant, or ``PLATFORM_TENANT_ID``, which no tenant context accepts. A padded ID is refused rather than stripped, so it never names a second
    tenant that looks like the first.

    Args:
        tenant_id: Tenant named by the operator.
    """
    try:
        require_tenant_id(tenant_id)
    except ValueError:
        raise invalid("tenant_id", TENANT_ID_MESSAGE) from None
    if tenant_id in (ALL_TENANTS, PLATFORM_TENANT_ID) or len(tenant_id) > MAX_TENANT_ID_LENGTH:
        raise invalid("tenant_id", TENANT_ID_MESSAGE)


def checked_email(raw: str) -> str:
    """Return the normalized email, or refuse an invalid one.

    Args:
        raw: Email as typed, in any case.

    Returns:
        The stripped, lowercase email.
    """
    try:
        return normalize_email(raw)
    except ValueError:
        raise invalid("email", "invalid email") from None


def bounded(value: str, *, field: str, longest: int) -> str:
    """Return ``value`` stripped, or refuse it when blank or longer than ``longest``.

    Args:
        value: Text as given.
        field: Name of the argument, for the error.
        longest: Most characters allowed once stripped.

    Returns:
        The stripped text.
    """
    stripped = value.strip()
    if not 1 <= len(stripped) <= longest:
        raise invalid(field, f"{field} must be 1 to {longest} characters")
    return stripped


def new_user(tenant_id: TenantId, email: str, display_name: str) -> NewUser:
    """Return a new user with a normalized email and a stripped, bounded display name.

    Args:
        tenant_id: Tenant the user joins.
        email: Email in any case.
        display_name: Name shown in listings.

    Returns:
        The user to add, with a new ID.
    """
    name = bounded(display_name, field="display_name", longest=MAX_DISPLAY_NAME_LENGTH)
    return NewUser(tenant_id, new_user_id(), checked_email(email), name)


def new_group(tenant_id: TenantId, name: str, *, field: str) -> NewGroup:
    """Return a new group with the stripped name, or refuse a blank or too long one.

    Args:
        tenant_id: Tenant the group belongs to.
        name: Group name as given.
        field: Name of the argument, for the error.

    Returns:
        The group to create, with a new ID.
    """
    try:
        return NewGroup(tenant_id, new_group_id(), name.strip())
    except ValueError:
        raise invalid(field, "group name must be 1 to 128 characters") from None


def check_key_name(name: str, *, field: str) -> None:
    """Refuse a key name that does not match ``KEY_NAME_RE``.

    Args:
        name: Key name as given.
        field: Name of the argument, for the error.
    """
    if KEY_NAME_RE.fullmatch(name) is None:
        raise invalid(field, "key name must be 1 to 128 lowercase letters, digits or '-'")


def check_grace(grace: timedelta) -> None:
    """Refuse a rotation grace outside 0 to 7 days.

    Args:
        grace: How long a rotated key keeps working.
    """
    if not timedelta(0) <= grace <= MAX_ROTATION_GRACE:
        raise invalid("grace", "grace must be from 0 to 7 days")


def page_after(limit: int, cursor: str | None, cursor_re: re.Pattern[str]) -> str | None:
    """Return the cursor to list after, or refuse a bad page size or malformed cursor.

    Args:
        limit: Page size asked for.
        cursor: Last ID of the previous page, or ``None`` for the first page.
        cursor_re: Shape of an ID of the listed kind.

    Returns:
        The cursor, unchanged.
    """
    if not 1 <= limit <= MAX_ADMIN_PAGE_LIMIT:
        raise invalid("limit", f"limit must be from 1 to {MAX_ADMIN_PAGE_LIMIT}")
    if cursor is not None and cursor_re.fullmatch(cursor) is None:
        raise invalid("cursor", "cursor is not an ID of the listed kind")
    return cursor


def check_grant_target(target: ResourceRef, tenant_id: TenantId) -> None:
    """Refuse a grant target that spans all tenants or lies in another tenant.

    Args:
        target: Target of the grant to create.
        tenant_id: The actor's tenant.
    """
    if target.all_tenants:
        raise invalid("target", ALL_TENANT_GRANT_MESSAGE)
    if target.tenant_id != tenant_id:
        raise invalid("target", OTHER_TENANT_GRANT_MESSAGE)
