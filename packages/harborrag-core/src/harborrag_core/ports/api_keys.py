"""Storage contracts the operator CLI lists and revokes API keys through.

Each ``ApiKeyManager`` method is one transaction that also records its own audit entry.
Servers check keys through the access service, and keys are issued by the access admin
service, not through these ports.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from harborrag_core.schemas.storage import StorageOperationContext


@dataclass(frozen=True, slots=True)
class ApiKeyRecord:
    """One stored API key; only the SHA-256 of its secret is kept.

    Attributes:
        key_id: Public identifier of the key, 24 lowercase hex characters.
        tenant_id: The one tenant the key may read.
        owner: Who the key acts for: a migrated key's old owner, such as ``user-alex``,
            and otherwise ``user:<user_id>`` or ``group:<group_id>``.
        name: Label chosen when the key was issued.
        secret_hash: SHA-256 of the whole key, as lowercase hex.
        environment: ``dev``, ``staging`` or ``prod``; the key works only there.
        created_at: When the key was issued.
        created_by: Who issued the key.
        expires_at: When the key stops being valid.
        revoked_at: When the key was revoked, or ``None`` while it is not.
        revoked_by: Who revoked the key.
        revocation_reason: Why the key was revoked.
    """

    key_id: str
    tenant_id: str
    owner: str
    name: str
    secret_hash: str
    environment: str
    created_at: datetime
    created_by: str
    expires_at: datetime
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    revocation_reason: str | None = None


class AuthStoreUnavailable(Exception):
    """The key store could not be reached or queried.

    Callers report it as an outage. It never means that a key is unknown.
    """


class ApiKeyManager(Protocol):
    """Lists and revokes keys for the operator CLI.

    Each change records an audit entry. Operations on one tenant's keys take a context
    scoped to that tenant. Operations that name a key by its ID alone take a platform
    context, because the ID names the tenant.
    """

    async def get_by_key_id(
        self, key_id: str, *, context: StorageOperationContext
    ) -> ApiKeyRecord | None:
        """Return the stored key with this ID, revoked and expired ones included.

        Args:
            key_id: Public identifier of the key.
            context: Must be platform-scoped, because the key's tenant is not known yet.

        Returns:
            The key, or ``None`` when no key has this ID.

        Raises:
            AuthStoreUnavailable: The store could not be read.
        """
        ...

    async def revoke(
        self, key_id: str, *, at: datetime, by: str, reason: str, context: StorageOperationContext
    ) -> bool:
        """Mark one active key revoked, returning False when unknown or already revoked."""
        ...

    async def revoke_by_owner(  # noqa: PLR0913 - the tenant, owner, audit fields and the storage context
        self,
        tenant_id: str,
        owner: str,
        *,
        at: datetime,
        by: str,
        reason: str,
        context: StorageOperationContext,
    ) -> list[str]:
        """Revoke every active key of ``owner`` in ``tenant_id`` and return their IDs."""
        ...

    async def list_for_tenant(
        self, tenant_id: str, *, context: StorageOperationContext
    ) -> list[ApiKeyRecord]:
        """Return every key of the tenant, revoked and expired ones included, newest first."""
        ...
