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

from harborrag_core.ports.api_keys import ApiKeyManager, ApiKeyRecord

MIN_LIFETIME = timedelta(hours=1)
"""The shortest lifetime a key may get."""
MAX_LIFETIME: dict[str, timedelta] = {
    "dev": timedelta(days=7),
    "staging": timedelta(days=30),
    "prod": timedelta(days=90),
}
"""The longest lifetime a key may get, by environment."""
KEY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
"""A key name: 1 to 128 lowercase letters, digits or hyphens, not starting with a hyphen."""
_MAX_REASON = 256


def _utc_now() -> datetime:
    """Return the current time, timezone-aware UTC."""
    return datetime.now(UTC)


class ApiKeyPolicyError(ValueError):
    """A revoke request that the key policy rejects."""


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
            operator: Who revokes the key, recorded with it.
            key_id: Key to revoke.
            reason: Why, at most 256 characters; recorded with the key.

        Returns:
            ``True`` when revoked now, ``False`` when unknown or already revoked.

        Raises:
            ApiKeyPolicyError: The reason is blank or longer than 256 characters.
        """
        self._validate_reason(reason)
        return await self._manager.revoke(key_id, at=self._clock(), by=operator, reason=reason)

    async def revoke_owner(
        self, *, operator: str, tenant_id: str, owner: str, reason: str
    ) -> list[str]:
        """Revoke every active key of one owner in one tenant.

        Args:
            operator: Who revokes the keys, recorded with them.
            tenant_id: Tenant of the keys; must not be blank.
            owner: ``user:<user_id>``, ``group:<group_id>``, or a migrated key's old owner.
            reason: Why, at most 256 characters; recorded with each key.

        Returns:
            The IDs of the keys revoked now.

        Raises:
            ApiKeyPolicyError: The reason is blank or too long, or the tenant is blank.
        """
        self._validate_reason(reason)
        if not tenant_id.strip():
            raise ApiKeyPolicyError("tenant_id must not be empty")
        return await self._manager.revoke_by_owner(
            tenant_id, owner, at=self._clock(), by=operator, reason=reason
        )

    async def list_keys(self, tenant_id: str) -> list[ApiKeyRecord]:
        """Return every key of one tenant, revoked ones included.

        Args:
            tenant_id: Tenant of the keys.

        Returns:
            The keys, newest first.
        """
        return await self._manager.list_for_tenant(tenant_id)

    @staticmethod
    def _validate_reason(reason: str) -> None:
        """Refuse a blank reason or one longer than 256 characters."""
        if not reason.strip() or len(reason) > _MAX_REASON:
            raise ApiKeyPolicyError("a revocation reason of at most 256 characters is required")
