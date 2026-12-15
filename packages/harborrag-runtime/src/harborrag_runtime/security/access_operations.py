"""Operator entry points for access administration, one coroutine per CLI command.

Each call opens the control-plane database with the operator's own credentials, runs one
operation and closes the engine again. Nothing here prints or logs a raw key:
``bootstrap_admin`` and ``reissue_admin_key`` hand it once to the caller's ``deliver`` and
return it in the result.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_core.schemas.ids import ApiKeyId
from harborrag_runtime.composition.access import open_access_admin

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from harborrag_core.security.access_admin import IssuedKey
    from harborrag_engine.security import BootstrapRequest, BootstrapResult
    from harborrag_runtime.config.settings import RuntimeSettings


def _forget_nothing(key_id: ApiKeyId) -> None:
    """Skip the cache drop: a CLI process holds no cached access contexts."""


async def bootstrap_admin(
    settings: RuntimeSettings,
    request: BootstrapRequest,
    *,
    deliver: Callable[[IssuedKey], Awaitable[None]],
) -> BootstrapResult:
    """Create a tenant's first admin: a user, an admin group, its tenant grant and a key.

    The key is delivered before the commit, so a failed delivery writes nothing.

    Args:
        settings: Runtime settings naming the control database.
        request: Tenant, admin user, operator, key and admin group to create.
        deliver: Puts the new key's raw secret where its holder can read it; an error it
            raises propagates and nothing is committed.

    Returns:
        The new IDs and the key, with the raw key shown this once.

    Raises:
        HarborAlreadyExistsError: The tenant already has an admin, or the email or group
            name is taken.
        HarborValidationError: A field of the request is out of bounds, such as a tenant
            ID that is blank, holds whitespace, is longer than 128 characters, or is ``*``
            or the reserved platform tenant.
    """
    resources = open_access_admin(settings, forget_key=_forget_nothing)
    try:
        return await resources.service.bootstrap_admin(request, deliver=deliver)
    finally:
        await resources.aclose()


async def reissue_admin_key(
    settings: RuntimeSettings,
    request: BootstrapRequest,
    *,
    deliver: Callable[[IssuedKey], Awaitable[None]],
) -> IssuedKey:
    """Issue a new key to an existing admin of the whole tenant, for a lost or expired key.

    The key is delivered before the commit, so a failed delivery writes nothing.

    Args:
        settings: Runtime settings naming the control database.
        request: Tenant, admin email, operator, key name and lifetime.
        deliver: Puts the new key's raw secret where its holder can read it; an error it
            raises propagates and nothing is committed.

    Returns:
        The key, with the raw key shown this once.

    Raises:
        HarborNotFoundError: No user of the tenant has this email and an admin grant on the
            whole tenant.
        HarborValidationError: A field of the request is out of bounds.
    """
    resources = open_access_admin(settings, forget_key=_forget_nothing)
    try:
        return await resources.service.reissue_admin_key(request, deliver=deliver)
    finally:
        await resources.aclose()
