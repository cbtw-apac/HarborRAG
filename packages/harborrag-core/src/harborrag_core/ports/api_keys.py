"""Storage contracts for API keys, as the MCP server, the HTTP API and the CLI use them.

``ApiKeyReader`` is all a server ever receives: one indexed lookup per request. Only a
key ID with no stored row is remembered, for up to 5 seconds, so a revoked key is
refused on the next call and a new key works within 5 seconds. ``ApiKeyManager`` is
the CLI's write side; each method is one transaction that also records its own audit
entry. Keys are issued by the access admin service, not through these ports.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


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
    """The key store could not be reached; callers must deny access."""


class ApiKeyReader(Protocol):
    """Looks keys up by ID for the servers that verify them."""

    async def get_by_key_id(self, key_id: str) -> ApiKeyRecord | None:
        """Return the stored key with this ID, revoked and expired ones included.

        Args:
            key_id: Public identifier taken from the presented key.

        Returns:
            The key, or ``None`` when no key has this ID.

        Raises:
            AuthStoreUnavailable: The store could not be read.
        """
        ...


class ApiKeyManager(Protocol):
    """Lists and revokes keys for the operator CLI; each change records an audit entry."""

    async def revoke(self, key_id: str, *, at: datetime, by: str, reason: str) -> bool:
        """Mark one active key revoked; False when unknown or already revoked."""
        ...

    async def revoke_by_owner(
        self, tenant_id: str, owner: str, *, at: datetime, by: str, reason: str
    ) -> list[str]:
        """Revoke every active key of ``owner`` in ``tenant_id``; returns their ids."""
        ...

    async def list_for_tenant(self, tenant_id: str) -> list[ApiKeyRecord]:
        """Return every key of the tenant, revoked and expired ones included, newest first."""
        ...
