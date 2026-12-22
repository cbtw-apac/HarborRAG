"""Rules for revoking and listing API keys, and the limits every issued key keeps.

No SQL and no transport here. Storage comes in through the ``harborrag_core`` port, so
the service is unit-tested with an in-memory fake. Servers check presented keys through
the access service. The lifetime and name limits here bound the keys the access admin
service issues.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from harborrag_core.domain.validation import require_tenant_id
from harborrag_core.ports.api_keys import ApiKeyManager, ApiKeyRecord
from harborrag_core.schemas.ids import TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.context import PLATFORM_TENANT_ID, AccessContext

MIN_LIFETIME = timedelta(hours=1)
"""The shortest lifetime a key may get."""
MAX_LIFETIME: dict[str, timedelta] = {
    "dev": timedelta(days=7),
    "staging": timedelta(days=90),
    "prod": timedelta(days=90),
}
"""The longest lifetime a key may get, by environment."""
KEY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
"""A key name: 1 to 128 lowercase letters, digits or hyphens, not starting with a hyphen."""
_MAX_REASON = 256
_MAX_OPERATOR = 255  # AccessContext.principal_id holds at most this many characters


def _utc_now() -> datetime:
    """Return the current time, timezone-aware UTC."""
    return datetime.now(UTC)


class ApiKeyPolicyError(ValueError):
    """A list or revoke request that the key policy rejects."""


class KeyNotFound(ApiKeyPolicyError):
    """A revoke named a key id that does not exist."""


class ApiKeyManagementService:
    """List and revoke keys. Every revocation needs a reason.

    Args:
        manager: Store the keys are listed and revoked in.
        environment: The environment this process runs in, one of ``MAX_LIFETIME``.
        clock: Current time, timezone-aware UTC.
    """

    def __init__(
        self,
        manager: ApiKeyManager,
        *,
        environment: str,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if environment not in MAX_LIFETIME:
            raise ValueError(f"unsupported key environment: {environment!r}")
        self._manager = manager
        self._environment = environment
        self._clock = clock

    async def revoke_key(self, *, operator: str, key_id: str, reason: str) -> bool:
        """Revoke one key.

        Args:
            operator: Who revokes the key, recorded with it; 1 to 255 characters.
            key_id: Key to revoke.
            reason: Why, at most 256 characters; recorded with the key.

        Returns:
            ``True`` when revoked now, ``False`` when it was already revoked.

        Raises:
            ApiKeyPolicyError: The operator or the reason is blank or too long.
            KeyNotFound: No key has this ID.
        """
        self._validate_operator(operator)
        self._validate_reason(reason)
        # A key id names its own tenant, so revoking by id is a platform operation.
        context = StorageOperationContext.platform(operator, operation_kind="mcp_key.revoke")
        revoked = await self._manager.revoke(
            key_id, at=self._clock(), by=operator, reason=reason, context=context
        )
        # False means unknown or already revoked; keys are never deleted, so a
        # lookup after the fact tells the two apart without a race.
        if not revoked and await self._manager.get_by_key_id(key_id, context=context) is None:
            raise KeyNotFound("no key with this id")  # no input echoed
        return revoked

    async def revoke_owner(
        self, *, operator: str, tenant_id: str, owner: str, reason: str
    ) -> list[str]:
        """Revoke every active key of one owner in one tenant.

        Args:
            operator: Who revokes the keys, recorded with them; 1 to 255 characters.
            tenant_id: The one tenant of the keys, without surrounding whitespace.
            owner: ``user:<user_id>``, ``group:<group_id>``, or a migrated key's old owner.
            reason: Why, at most 256 characters; recorded with each key.

        Returns:
            The IDs of the keys revoked now.

        Raises:
            ApiKeyPolicyError: The operator or the reason is blank or too long, or the
                tenant ID is blank, padded or the reserved platform scope.
        """
        self._validate_operator(operator)
        self._validate_reason(reason)
        context = self._tenant_context(operator, tenant_id, "mcp_key.revoke_owner")
        return await self._manager.revoke_by_owner(
            tenant_id, owner, at=self._clock(), by=operator, reason=reason, context=context
        )

    async def list_keys(self, *, operator: str, tenant_id: str) -> list[ApiKeyRecord]:
        """Return every key of one tenant, revoked ones included.

        Args:
            operator: Who lists the keys; 1 to 255 characters.
            tenant_id: The one tenant of the keys, without surrounding whitespace.

        Returns:
            The keys, newest first.

        Raises:
            ApiKeyPolicyError: The operator is blank or too long, or the tenant ID is
                blank, padded or the reserved platform scope.
        """
        self._validate_operator(operator)
        context = self._tenant_context(operator, tenant_id, "mcp_key.list")
        return await self._manager.list_for_tenant(tenant_id, context=context)

    @staticmethod
    def _tenant_context(
        operator: str, tenant_id: str, operation_kind: str
    ) -> StorageOperationContext:
        """Return the context of one tenant's keys, or refuse an ID that names no one tenant."""
        try:
            require_tenant_id(tenant_id)
        except ValueError as error:
            raise ApiKeyPolicyError(str(error)) from None
        if tenant_id == PLATFORM_TENANT_ID:
            raise ApiKeyPolicyError("tenant_id must name a tenant, not the reserved platform scope")
        access = AccessContext(principal_id=operator, tenant_id=TenantId(tenant_id))
        return StorageOperationContext.for_access(access, operation_kind=operation_kind)

    @staticmethod
    def _validate_operator(operator: str) -> None:
        """Refuse a blank operator or one longer than 255 characters."""
        if not operator.strip() or len(operator) > _MAX_OPERATOR:
            raise ApiKeyPolicyError("the operator identity must be 1-255 characters")

    @staticmethod
    def _validate_reason(reason: str) -> None:
        """Refuse a blank reason or one longer than 256 characters."""
        if not reason.strip() or len(reason) > _MAX_REASON:
            raise ApiKeyPolicyError("a revocation reason of at most 256 characters is required")
