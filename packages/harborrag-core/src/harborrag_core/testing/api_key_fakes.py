"""In-memory MCP reader-key and tenant stores that enforce their ports' storage contexts.

Each method checks its ``context`` the way the SQL adapters do: operations addressed by
key ID alone, and tenant discovery, need a platform-scoped context; operations on one
tenant's keys need a context scoped to exactly that tenant.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING

from harborrag_core.ports.api_keys import ApiKeyRecord
from harborrag_core.schemas.storage import StorageOperationContext

if TYPE_CHECKING:
    from harborrag_core.ports.api_keys import ApiKeyManager, ApiKeyReader
    from harborrag_core.ports.tenants import TenantDirectory


@dataclass(slots=True)
class FakeApiKeyStore:
    """``ApiKeyReader`` and ``ApiKeyManager`` over a dict of records keyed by key ID."""

    records: dict[str, ApiKeyRecord] = field(default_factory=dict)

    async def get_by_key_id(
        self, key_id: str, *, context: StorageOperationContext
    ) -> ApiKeyRecord | None:
        """Return the record with ``key_id``, or ``None``; needs a platform context."""
        context.require_platform()
        return self.records.get(key_id)

    async def create(self, record: ApiKeyRecord, *, context: StorageOperationContext) -> None:
        """Store ``record``; needs a context scoped to the record's tenant.

        Raises:
            ValueError: A record with the same key ID is already stored.
        """
        context.require_tenant(record.tenant_id)
        if record.key_id in self.records:
            raise ValueError("a key with this id already exists")
        self.records[record.key_id] = record

    async def revoke(
        self, key_id: str, *, at: datetime, by: str, reason: str, context: StorageOperationContext
    ) -> bool:
        """Revoke one active key; False when unknown or already revoked. Needs a platform context."""
        context.require_platform()
        record = self.records.get(key_id)
        if record is None or record.revoked_at is not None:
            return False
        self.records[key_id] = replace(
            record, revoked_at=at, revoked_by=by, revocation_reason=reason
        )
        return True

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
        """Revoke every active, unexpired key of ``owner`` in ``tenant_id``; needs that tenant."""
        context.require_tenant(tenant_id)
        revoked = []
        for key_id, record in self.records.items():
            if (
                (record.tenant_id, record.owner) == (tenant_id, owner)
                and record.revoked_at is None
                and record.expires_at > at
            ):
                self.records[key_id] = replace(
                    record, revoked_at=at, revoked_by=by, revocation_reason=reason
                )
                revoked.append(key_id)
        return revoked

    async def list_for_tenant(
        self, tenant_id: str, *, context: StorageOperationContext
    ) -> list[ApiKeyRecord]:
        """List ``tenant_id``'s keys newest first, key ID breaking ties; needs that tenant."""
        context.require_tenant(tenant_id)
        mine = [record for record in self.records.values() if record.tenant_id == tenant_id]
        mine.sort(key=lambda record: record.key_id)
        mine.sort(key=lambda record: record.created_at, reverse=True)
        return mine


@dataclass(slots=True)
class FakeTenantDirectory:
    """``TenantDirectory`` over a fixed set of known tenant IDs."""

    known: set[str] = field(default_factory=set)

    async def exists(self, tenant_id: str, *, context: StorageOperationContext) -> bool:
        """Whether ``tenant_id`` is known; tenant discovery needs a platform context."""
        context.require_platform()
        return tenant_id in self.known


if TYPE_CHECKING:
    # mypy checks src but not tests: these assignments fail type checking when a fake
    # stops matching its port.
    _reader: ApiKeyReader = FakeApiKeyStore()
    _manager: ApiKeyManager = FakeApiKeyStore()
    _directory: TenantDirectory = FakeTenantDirectory()
