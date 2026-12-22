"""Bounds on the arguments of the access admin use cases.

Each check refuses with ``HarborValidationError`` whose ``details["field"]`` names the
argument at fault, before anything is read, delivered or written. No message holds the
refused value.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE, has_invisible_character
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
from harborrag_core.storage.namespace import tenant_namespace

from .api_key_service import KEY_NAME_RE, MAX_LIFETIME, MIN_LIFETIME

if TYPE_CHECKING:
    from .access_admin_service import BootstrapRequest

ALL_TENANT_GRANT_MESSAGE = "all-tenant grants cannot be created"
OTHER_TENANT_GRANT_MESSAGE = "grants on another tenant cannot be created"
TENANT_ID_MESSAGE = (
    "tenant_id must be 1 to 128 ASCII letters, digits, '.', '_' or '-', starting with a "
    "letter or digit"
)
MAX_TENANT_ID_LENGTH = 128
"""The longest tenant ID ``tenant_namespace`` accepts."""
MAX_REASON_LENGTH = 256
MAX_DISPLAY_NAME_LENGTH = 256
MAX_OPERATOR_LENGTH = 143
"""The 160-character audit actor column minus the 17-character ``system:bootstrap:`` prefix."""


def invalid(field: str, message: str) -> HarborValidationError:
    """Build a validation error that names the argument at fault.

    Args:
        field: Name of the argument.
        message: What the argument must be; never the refused value.

    Returns:
        The error, with ``details["field"]`` set to ``field``.
    """
    return HarborValidationError(message, details={"field": field})


def check_storable(value: str, *, field: str) -> None:
    """Refuse text holding a NUL or a lone surrogate, which PostgreSQL cannot store.

    Both are valid in JSON. Sent on, they fail as an outage, and the driver's error can
    quote the value.

    Args:
        value: Text as given.
        field: Name of the argument, for the error.
    """
    if "\x00" in value or any("\ud800" <= character <= "\udfff" for character in value):
        raise invalid(field, f"{field} holds a character that cannot be stored")


def check_tenant_id(tenant_id: TenantId, *, field: str = "tenant_id") -> None:
    """Refuse a tenant ID that the rest of HarborRAG would not accept as one tenant.

    The ID must follow ``tenant_namespace``, which names the tenant's vector collections,
    graph and object prefix. It must not be ``*``, which reads as every tenant, or
    ``PLATFORM_TENANT_ID``, which no tenant context accepts. A padded ID is refused rather
    than stripped, so it never names a second tenant that looks like the first.

    Args:
        tenant_id: Tenant named by the operator or the caller.
        field: Name of the input that carried it, for the error.
    """
    if has_invisible_character(tenant_id):
        raise invalid(field, TENANT_ID_CHARACTER_MESSAGE)
    try:
        tenant_namespace(tenant_id)
    except ValueError:
        raise invalid(field, TENANT_ID_MESSAGE) from None
    if tenant_id in (ALL_TENANTS, PLATFORM_TENANT_ID):
        raise invalid(field, TENANT_ID_MESSAGE)


def checked_email(raw: str) -> str:
    """Return the normalized email, or refuse an invalid one.

    Args:
        raw: Email as typed, in any case.

    Returns:
        The stripped, lowercase email.
    """
    check_storable(raw, field="email")
    try:
        return normalize_email(raw)
    except ValueError:
        raise invalid("email", "invalid email") from None


def bounded(value: str, *, field: str, longest: int) -> str:
    """Return ``value`` stripped, or refuse it when blank, too long or not storable.

    Args:
        value: Text as given.
        field: Name of the argument, for the error.
        longest: Most characters allowed once stripped.

    Returns:
        The stripped text.
    """
    check_storable(value, field=field)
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
    check_storable(name, field=field)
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
        raise invalid(
            field,
            "key name must be 1 to 128 lowercase letters, digits or '-', starting with a letter or digit",
        )


def check_lifetime(lifetime: timedelta, environment: str) -> None:
    """Refuse a key lifetime outside 1 hour to the environment's maximum.

    Args:
        lifetime: How long the key works.
        environment: Environment the key is for, one of ``MAX_LIFETIME``.
    """
    longest = MAX_LIFETIME[environment]
    if not MIN_LIFETIME <= lifetime <= longest:
        raise invalid("lifetime", f"lifetime must be from 1 hour to {longest.days} days")


def check_reissue(request: BootstrapRequest, environment: str) -> None:
    """Refuse a reissue whose arguments are out of bounds, without reading the store.

    Args:
        request: The reissue; its display name and group name are not used.
        environment: Environment the key is for.
    """
    check_tenant_id(request.tenant_id)
    bounded(request.operator, field="operator", longest=MAX_OPERATOR_LENGTH)
    checked_email(request.email)
    check_key_name(request.key_name, field="key_name")
    check_lifetime(request.lifetime, environment)


def check_bootstrap(request: BootstrapRequest, environment: str) -> None:
    """Refuse a bootstrap whose arguments are out of bounds, without reading the store.

    Args:
        request: The bootstrap.
        environment: Environment the key is for.
    """
    check_reissue(request, environment)
    new_user(request.tenant_id, request.email, request.display_name)
    new_group(request.tenant_id, request.group_name, field="group_name")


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
