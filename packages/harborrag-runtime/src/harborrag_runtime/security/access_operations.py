"""Operator entry points for access administration, one coroutine per CLI command.

Each call opens the control-plane database with the operator's own credentials, runs one
operation and closes every engine it opened again. Nothing here prints or logs a raw key:
``bootstrap_admin`` and ``reissue_admin_key`` hand it once to the caller's ``deliver`` and
return it in the result, and ``reset_canary`` returns its keys as ``SecretStr``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from harborrag_core.observability.log_events import log_event
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_engine.security import CanaryResetTools, check_reset_allowed, reset_canary_corpus
from harborrag_runtime.composition.access import open_access_admin, open_access_resources

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Sequence

    from harborrag_core.ports.canary import CanarySourceSink
    from harborrag_core.security.access_admin import IssuedKey
    from harborrag_engine.security import BootstrapRequest, BootstrapResult, CanaryResetResult
    from harborrag_runtime.config.settings import RuntimeSettings

logger = logging.getLogger("harborrag.runtime.security.access_operations")

UNCLOSED_STORES_NOTE = "closing the access stores also failed"
"""Start of the note a failed canary reset gets when closing its stores fails as well."""
_STORE_NOT_CLOSED_EVENT = "access_operations.store_not_closed"


@dataclass(frozen=True)
class CanaryResetOutcome:
    """A canary reset that succeeded, and how closing its access stores went.

    Attributes:
        result: The raw keys, the sink's IDs and the end state.
        unclosed: Type name of each error that closing an access store raised, empty
            when both closed. The reset's keys are live either way.
    """

    result: CanaryResetResult
    unclosed: tuple[str, ...] = ()


def _forget_nothing(key_id: ApiKeyId) -> None:
    """Skip the cache drop: a CLI process holds no cached access contexts."""


async def bootstrap_admin(
    settings: RuntimeSettings,
    request: BootstrapRequest,
    *,
    deliver: Callable[[IssuedKey], Awaitable[None]],
) -> BootstrapResult:
    """Create a tenant's first admin user, admin group, tenant grant and key.

    The key is delivered before the commit, so a failed delivery writes nothing. An error
    closing the store afterwards only logs a warning, since the outcome is settled by then.

    Args:
        settings: Runtime settings naming the control database.
        request: Tenant, admin user, operator, key and admin group to create.
        deliver: Puts the new key's raw secret where its holder can read it. An error it
            raises propagates, and nothing is committed.

    Returns:
        The new IDs and the key, with the raw key shown this once.

    Raises:
        HarborAlreadyExistsError: The tenant already has an admin, or the email or group
            name is taken.
        HarborValidationError: A field of the request is out of bounds, such as a tenant
            ID that no store could name.
    """
    resources = open_access_admin(settings, forget_key=_forget_nothing)
    try:
        return await resources.service.bootstrap_admin(request, deliver=deliver)
    finally:
        await _close_all([resources.aclose])


async def reissue_admin_key(
    settings: RuntimeSettings,
    request: BootstrapRequest,
    *,
    deliver: Callable[[IssuedKey], Awaitable[None]],
) -> IssuedKey:
    """Issue a new key to an existing tenant admin whose key was lost or expired.

    The admin's other keys stay as they are.

    The key is delivered before the commit, so a failed delivery writes nothing. An error
    closing the store afterwards only logs a warning, since the outcome is settled by then.

    Args:
        settings: Runtime settings naming the control database.
        request: Tenant, admin email, operator, key name and lifetime.
        deliver: Puts the new key's raw secret where its holder can read it. An error it
            raises propagates, and nothing is committed.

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
        await _close_all([resources.aclose])


async def reset_canary(
    settings: RuntimeSettings,
    sink: CanarySourceSink,
    *,
    operator: str,
    tenants: Collection[str] | None = None,
) -> CanaryResetOutcome:
    """Put the canary test tenants of the control database back to the corpus.

    The guard runs before anything opens: outside dev, or for a tenant that is not a
    corpus test tenant, the reset is refused. Then the access service and the admin
    service open on the control database, the admin service dropping each key it revokes
    from the access service's cache. Both close again whatever happens. A close error
    never replaces the reset's own outcome. After a reset that succeeded it is named in
    the outcome. After one that failed it is noted on the reset's error.

    Args:
        settings: Runtime settings naming the control database and the environment.
        sink: Where the corpus's projects, sources and documents are written.
        operator: Who runs the reset, 1 to 143 characters once stripped. The audit rows of
            each corpus admin's key name ``system:bootstrap:<operator>``.
        tenants: Tenants to reset, or ``None`` for every corpus tenant.

    Returns:
        The reset's result, and in ``unclosed`` the type name of each error that closing
        the stores met. No close error is raised.

    Raises:
        CanaryResetRefusedError: The environment is not dev, a tenant is not a corpus test
            tenant, or a tenant holds a source the corpus does not name. Nothing was
            written. With ``NO_ACTING_ADMIN``, a tenant's corpus admin can no longer act,
            and the tenants reset before it were written.
        HarborError: The reset failed part way, such as a failed ingestion that the sink
            names by source key. The reset attempted to revoke every key it issued, and
            a note says how many it could not.
    """
    named = (
        tuple(tenant.tenant_id for tenant in CANARY_CORPUS.tenants)
        if tenants is None
        else tuple(tenants)
    )
    tenant_ids = check_reset_allowed(CANARY_CORPUS, named, environment=settings.env)
    closers: list[Callable[[], Awaitable[None]]] = []
    try:
        tools = await _open_tools(settings, sink, closers)
        result = await reset_canary_corpus(
            tools, environment=settings.env, operator=operator, tenants=tenant_ids
        )
    except BaseException as failure:
        unclosed = await _close_all(closers)
        if unclosed:
            failure.add_note(f"{UNCLOSED_STORES_NOTE} ({', '.join(unclosed)})")
        raise
    return CanaryResetOutcome(result, await _close_all(closers))


async def _open_tools(
    settings: RuntimeSettings,
    sink: CanarySourceSink,
    closers: list[Callable[[], Awaitable[None]]],
) -> CanaryResetTools:
    """Open the access and admin services, adding each one's close to ``closers``."""
    resources = open_access_resources(settings)
    closers.append(resources.aclose)
    await resources.start()
    admin = open_access_admin(settings, forget_key=resources.service.forget_key)
    closers.append(admin.aclose)
    return CanaryResetTools(admin=admin.service, access=resources.service, sink=sink)


async def _close_all(closers: Sequence[Callable[[], Awaitable[None]]]) -> tuple[str, ...]:
    """Close every opened store at once and name the type of each close error.

    Every store is closed even when another one fails, and each failure is kept. Each one
    is logged by its type only, never its message. A cancellation while closing is raised
    again.
    """
    outcomes = await asyncio.gather(
        *(close() for close in reversed(closers)), return_exceptions=True
    )
    for outcome in outcomes:
        if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
            raise outcome
    unclosed = tuple(type(outcome).__name__ for outcome in outcomes if outcome is not None)
    for error_type in unclosed:
        log_event(logger, _STORE_NOT_CLOSED_EVENT, level=logging.WARNING, error_type=error_type)
    return unclosed
