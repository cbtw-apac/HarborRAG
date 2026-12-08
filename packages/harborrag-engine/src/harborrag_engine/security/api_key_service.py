"""Rules for API keys: what makes a presented key valid, and how keys are revoked.

No SQL and no transport here. Storage comes in through the ``harborrag_core``
ports, so both services are unit-tested with in-memory fakes. The lifetime and name
limits here also bound the keys the access admin service issues.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from harborrag_core.ports.api_keys import ApiKeyManager, ApiKeyReader, ApiKeyRecord
from harborrag_core.security.api_keys import hash_matches, parse_key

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
_MISS_TTL = timedelta(seconds=5)
_MISS_CACHE_SIZE = 10_000


def _utc_now() -> datetime:
    """Return the current time, timezone-aware UTC."""
    return datetime.now(UTC)


class ApiKeyPolicyError(ValueError):
    """A revoke request that the key policy rejects."""


@dataclass(frozen=True, slots=True)
class VerifiedKey:
    """A presented key that passed every check.

    Attributes:
        key_id: Public identifier of the key.
        tenant_id: The one tenant the key may read.
        owner: Who the key acts for: a migrated key's old owner, such as ``user-alex``,
            and otherwise ``user:<user_id>`` or ``group:<group_id>``.
        expires_at: When the key stops being valid.
    """

    key_id: str
    tenant_id: str
    owner: str
    expires_at: datetime


class ApiKeyVerificationService:
    """Decide whether a presented key may read one tenant.

    A key ID with no stored row is remembered for a few seconds, so repeating a
    made-up key does not cost a lookup each time. Only that miss is remembered:
    a wrong secret, a revoked or expired key and a store outage are looked up on
    every call.

    Args:
        reader: Store the keys are looked up in.
        environment: The environment this process runs in; a key of another is refused.
        clock: Current time, timezone-aware UTC.
    """

    def __init__(
        self,
        reader: ApiKeyReader,
        *,
        environment: str,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._reader = reader
        self._environment = environment
        self._clock = clock
        self._misses: dict[str, datetime] = {}

    async def verify_key(self, raw_key: str) -> VerifiedKey | None:
        """Check a presented key against its stored row.

        A malformed key, or one from another environment, is refused without a lookup. A
        stored wildcard tenant is refused too: downstream it would become a grant on every
        tenant, and issuance never writes one.

        Args:
            raw_key: The key exactly as the caller presented it.

        Returns:
            The verified key, or ``None`` to deny.

        Raises:
            AuthStoreUnavailable: The key store could not be read; deny, but tell it apart.
        """
        parsed = parse_key(raw_key)
        if parsed is None or parsed.environment != self._environment:
            return None
        if self._recently_missed(parsed.key_id):
            return None
        record = await self._reader.get_by_key_id(parsed.key_id)
        if record is None:
            self._remember_miss(parsed.key_id)
            return None
        if not hash_matches(raw_key, record.secret_hash):
            return None
        if record.revoked_at is not None:
            return None
        if record.expires_at <= self._clock():
            return None
        if record.environment != self._environment:
            return None
        if record.tenant_id == "*":
            return None
        return VerifiedKey(
            key_id=record.key_id,
            tenant_id=record.tenant_id,
            owner=record.owner,
            expires_at=record.expires_at,
        )

    def _recently_missed(self, key_id: str) -> bool:
        """Whether ``key_id`` had no stored row less than ``_MISS_TTL`` ago."""
        expires_at = self._misses.get(key_id)
        if expires_at is None:
            return False
        if expires_at > self._clock():
            return True
        del self._misses[key_id]
        return False

    def _remember_miss(self, key_id: str) -> None:
        """Remember a key ID with no stored row, dropping the oldest entries when full."""
        while len(self._misses) >= _MISS_CACHE_SIZE:
            del self._misses[next(iter(self._misses))]
        self._misses[key_id] = self._clock() + _MISS_TTL


class ApiKeyManagementService:
    """List and revoke keys; every revocation needs a reason.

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
