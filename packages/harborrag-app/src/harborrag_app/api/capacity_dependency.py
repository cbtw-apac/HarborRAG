"""FastAPI dependencies applying capacity leases and server-owned deadlines."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request

from harborrag_app.api.auth.access import AuthorizedDependency
from harborrag_app.operations.principal import Principal
from harborrag_core.contracts.errors import HarborConnectionError

from .capacity import ApiCapacityLimiter
from .capacity_scope import MULTI_TENANT_CAPACITY_KEY, CapacityScope
from .deadline import server_deadline
from .settings import ApiSettings

logger = logging.getLogger("harborrag.app.api.capacity")


def capacity_scope_for(principal: Principal) -> CapacityScope:
    """Charge a request to its user, its credential, and its tenant.

    The key check gives every HTTP principal exactly one tenant, the one the request
    acts in, and that tenant is the key. A principal that holds any other number of
    tenants falls back to one shared pool. A key per combination of tenants would give its
    holder a private aggregate ceiling.

    Args:
        principal: The caller the key check verified.

    Returns:
        The user, credential and tenant buckets the request is charged to.
    """
    tenant_ids = principal.tenant_ids
    tenant_id = next(iter(tenant_ids)) if len(tenant_ids) == 1 else MULTI_TENANT_CAPACITY_KEY
    return CapacityScope(
        tenant_id=tenant_id,
        principal_id=principal.subject,
        user_id=principal.user_id,
    )


async def hold_api_capacity(
    request: Request, authorized: AuthorizedDependency
) -> AsyncIterator[None]:
    """Hold a user, principal and tenant slot for the full request body.

    Request-scoped (FastAPI's default for yield dependencies): the lease is
    released only after the response -- for ``StreamingResponse`` bodies, after
    the last frame -- so in-flight streams keep counting against the caller.

    Redis leases expire automatically. Do not replace an otherwise successful response merely
    because best-effort cleanup failed.

    Args:
        request: The request being served.
        authorized: The caller the key check verified.

    Yields:
        None: Nothing; the slot is held until the response ends.
    """
    limiter: ApiCapacityLimiter = request.app.state.api_capacity_limiter
    scope = capacity_scope_for(authorized.principal)
    lease_id = await limiter.reserve(scope)
    try:
        yield
    finally:
        try:
            await limiter.release(scope, lease_id)
        except HarborConnectionError:
            logger.exception("Failed to release API capacity lease")


async def require_api_capacity(
    request: Request,
    _lease: Annotated[None, Depends(hold_api_capacity)],
) -> AsyncIterator[None]:
    """Enforce the server deadline on handler execution while a slot is held.

    Must be declared with ``scope="function"`` (see ``ApiCapacityDependency``)
    so the timeout is disarmed once the handler returns. With the default
    request scope it would stay armed across a ``StreamingResponse`` body and
    cancel SSE streams mid-flight with no terminal ``error`` frame; streams
    carry their own deadline instead (``ApiSettings.api_stream_timeout_seconds``).

    Args:
        request: The request being served.
        _lease: The capacity slot, held until the response ends.

    Yields:
        None: Control to the handler.

    Raises:
        HarborDeadlineExceeded: The handler ran past the deadline.
    """
    settings: ApiSettings = request.app.state.settings
    async with server_deadline(settings.api_request_timeout_seconds):
        yield


ApiCapacityDependency = Annotated[None, Depends(require_api_capacity, scope="function")]
