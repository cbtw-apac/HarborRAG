"""What an admin's grants reach, and the errors the access admin service refuses with.

Everything here decides from grants already read; only ``holds_all_grant`` and
``VisibleGrants`` read the permission store, and both read fresh. A refusal is the one
not-found error whether the item is missing or out of reach, so nothing tells them apart.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import assert_never

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.ports.access import PermissionReader
from harborrag_core.schemas.ids import GroupId, TenantId
from harborrag_core.security.access_rules import (
    FORBIDDEN_MESSAGE,
    NOT_FOUND_MESSAGE,
    Action,
    ActionOutcome,
    action_outcome,
)
from harborrag_core.security.grants import (
    Caller,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
    covers,
)

from .decision import note_check_refusal

INVALID_CREDENTIALS_MESSAGE = "missing or invalid credentials"
"""The 401 message of an actor whose key is revoked, expired, gone or not its own."""


def invalid_credentials() -> HarborAuthError:
    """Build the one error for an actor whose key no longer authenticates it."""
    return HarborAuthError(INVALID_CREDENTIALS_MESSAGE)


def not_found() -> HarborNotFoundError:
    """Build the one not-found error, the same for a missing and an unreachable item."""
    return HarborNotFoundError(NOT_FOUND_MESSAGE)


def forbidden() -> HarborAuthError:
    """Build the error for a role that is too low."""
    return HarborAuthError(FORBIDDEN_MESSAGE, forbidden=True)


@contextmanager
def path_ids_not_found(path_fields: frozenset[str]) -> Iterator[None]:
    """Turn a store error about an ID taken from the path into the one not-found error.

    The store's not-found error is replaced, and so is an unknown reference whose field is
    one of ``path_fields``. Neither is chained, so nothing tells unknown from foreign.

    Args:
        path_fields: Fields of the change that the request path supplied.

    Yields:
        None: Control to the store call being guarded.
    """
    try:
        yield
    except HarborNotFoundError:
        raise not_found() from None
    except UnknownReferenceError as error:
        if error.details.get("field") not in path_fields:
            raise
        raise not_found() from None


def manage_outcome(grants: Sequence[Grant], target: ResourceRef) -> ActionOutcome:
    """Decide whether the grants let the actor manage access on ``target``.

    An all-tenants target, which only an existing ALL grant has, is managed only by an
    all-tenants admin. Anyone else gets not found, as ``list_grants`` never shows it to them.

    Args:
        grants: The actor's fresh grants.
        target: Tenant, project or source whose access is managed.

    Returns:
        ``ALLOWED``, ``NOT_FOUND`` or ``FORBIDDEN``.
    """
    if not target.all_tenants:
        return action_outcome(grants, Action.MANAGE_ACCESS, target)
    if is_all_admin(grants):
        return ActionOutcome.ALLOWED
    return ActionOutcome.NOT_FOUND


def raise_unless_allowed(outcome: ActionOutcome) -> None:
    """Raise the error for an outcome that is not ``ALLOWED``, noted on the request's decision."""
    match outcome:
        case ActionOutcome.ALLOWED:
            return
        case ActionOutcome.NOT_FOUND:
            refusal = not_found()
            note_check_refusal(refusal)
            raise refusal
        case ActionOutcome.FORBIDDEN:
            raise forbidden()
        case _:
            assert_never(outcome)


def is_all_admin(grants: Sequence[Grant]) -> bool:
    """Tell whether the grants include an admin grant on all tenants."""
    return any(grant.role is GrantRole.ADMIN and grant.target.all_tenants for grant in grants)


def any_all_grant(grants: Sequence[Grant]) -> bool:
    """Tell whether any of the grants spans all tenants."""
    return any(grant.target.all_tenants for grant in grants)


def group_principal(tenant_id: TenantId, group_id: GroupId) -> Caller:
    """Return a group as a principal: a service caller acting as the group."""
    return Caller(CallerKind.SERVICE, group_id, tenant_id)


async def holds_all_grant(reader: PermissionReader, principal: Caller) -> bool:
    """Tell whether a principal holds any ALL grant, read fresh.

    An unknown user or group holds none.

    Args:
        reader: Permission store to read the principal's grants from.
        principal: User, or group as ``group_principal`` gives it.

    Returns:
        ``True`` when one of the principal's grants spans all tenants.
    """
    _, held = await reader.caller_grants(principal)
    return any_all_grant(held)


class VisibleGrants:
    """Decides which grants an admin may list, looking up each group's ALL grants once.

    Args:
        reader: Permission store to read group grants from.
        tenant_id: The actor's tenant.
        admin_targets: What the actor's admin grants cover.
    """

    def __init__(
        self,
        reader: PermissionReader,
        tenant_id: TenantId,
        admin_targets: Sequence[ResourceRef],
    ) -> None:
        self._reader = reader
        self._tenant_id = tenant_id
        self._admin_targets = admin_targets
        self._all_admin = any(target.all_tenants for target in admin_targets)
        self._beyond_reach: dict[GroupId, bool] = {}

    async def require_group(self, group_id: GroupId) -> None:
        """Fail with not found unless the group is in the tenant and within the admin's reach.

        An unknown group, another tenant's group, and a group holding an ALL grant when the
        admin holds no ALL admin grant all get the one not-found error. The one fresh read
        of the group's grants is kept for ``shows``.

        Args:
            group_id: Group whose grants are to be listed, from the request.
        """
        group_ids, held = await self._reader.caller_grants(
            group_principal(self._tenant_id, group_id)
        )
        self._beyond_reach[group_id] = any_all_grant(held)
        if group_id not in group_ids or (self._beyond_reach[group_id] and not self._all_admin):
            raise not_found()

    async def shows(self, grant: Grant) -> bool:
        """Tell whether the admin may see ``grant``.

        Args:
            grant: A grant of the actor's tenant.

        Returns:
            ``True`` when an admin target covers it and its group is within reach.
        """
        if not _is_covered(grant, self._admin_targets):
            return False
        if self._all_admin:
            return True
        if grant.group_id not in self._beyond_reach:
            self._beyond_reach[grant.group_id] = await holds_all_grant(
                self._reader, group_principal(self._tenant_id, grant.group_id)
            )
        return not self._beyond_reach[grant.group_id]


def _is_covered(grant: Grant, admin_targets: Sequence[ResourceRef]) -> bool:
    """Tell whether one of the admin targets covers the grant's target."""
    return any(covers(target, grant.target) for target in admin_targets)
