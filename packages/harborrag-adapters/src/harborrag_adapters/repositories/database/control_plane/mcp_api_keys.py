"""SQL implementations of the API key ports, over ``acl_api_keys``.

A key that migration 0055 moved keeps its old owner, ``legacy_owner``, so it still acts
for the owner its conversations and memories belong to. Every other key's owner is
``user:<user_id>`` or ``group:<group_id>``, read from the key row alone: the MCP login
may read no other access table. Each revocation writes one ``acl_audit_log`` row that
names the operator and never the reason.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_core.invariants import require
from harborrag_core.ports.api_keys import ApiKeyRecord
from harborrag_core.schemas.ids import GroupId, TenantId, UserId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.access_admin import AuditAction, AuditActor
from harborrag_core.security.grants import Caller, CallerKind

from .schemas_access import AclApiKeyRow, AclAuditLogRow
from .session import SessionFactory
from .store_errors import store_errors
from .tenant_lock import lock_tenant

CLI_ACTOR = AuditActor.system("cli")
"""The actor of every revocation made through the operator CLI."""
KEY_TARGET = "key"
"""The ``target_kind`` of a key's audit row, as the admin store writes it."""


def _store_errors() -> AbstractContextManager[None]:
    """Return the shared mapping of store failures, worded for the key store."""
    return store_errors("MCP key store is unavailable")


def _owner(row: AclApiKeyRow) -> str:
    """Return who a key acts for: its old owner if migrated, else its user or group."""
    if row.legacy_owner is not None:
        return row.legacy_owner
    tenant_id = TenantId(row.tenant_id)
    if row.user_id is not None:
        return Caller(CallerKind.USER, UserId(row.user_id), tenant_id).principal_id
    group_id = require(row.group_id, "an API key row has neither a user nor a group")
    return Caller(CallerKind.SERVICE, GroupId(group_id), tenant_id).principal_id


def _owned_by(tenant_id: str, owner: str) -> sa.ColumnElement[bool]:
    """Return the condition that picks the keys of ``owner`` in ``tenant_id``.

    ``user:<id>`` names the user that owns a key. ``group:<id>`` names the owning group,
    keys migration 0055 moved into it included. Any other owner is a migrated key's old
    owner.
    """
    _, _, owner_id = owner.partition(":")
    tenant = TenantId(tenant_id)
    if owner == Caller(CallerKind.USER, UserId(owner_id), tenant).principal_id:
        return AclApiKeyRow.user_id == owner_id
    if owner == Caller(CallerKind.SERVICE, GroupId(owner_id), tenant).principal_id:
        return AclApiKeyRow.group_id == owner_id
    return AclApiKeyRow.legacy_owner == owner


def _to_record(row: AclApiKeyRow) -> ApiKeyRecord:
    """Return the port's view of a stored key."""
    return ApiKeyRecord(
        key_id=row.key_id,
        tenant_id=row.tenant_id,
        owner=_owner(row),
        name=row.name,
        secret_hash=row.secret_hash,
        environment=row.environment,
        created_at=row.created_at,
        created_by=row.created_by,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        revoked_by=row.revoked_by,
        revocation_reason=row.revocation_reason,
    )


def _revoke_statement(*, at: datetime, by: str, reason: str) -> sa.Update:
    """Start an UPDATE that revokes the matching keys that are not revoked yet.

    The ``IS NULL`` guard lets the database decide which call revokes a key, so the
    first revocation's time, actor and reason are kept even when two revocations race.
    """
    return (
        sa.update(AclApiKeyRow)
        .where(AclApiKeyRow.revoked_at.is_(None))
        .values(revoked_at=at, revoked_by=by, revocation_reason=reason)
        .returning(AclApiKeyRow.key_id, AclApiKeyRow.tenant_id, AclApiKeyRow.created_at)
        .execution_options(synchronize_session=False)
    )


def _audit_revocations(
    session: AsyncSession, revoked: Sequence[sa.Row[Any]], *, at: datetime, by: str
) -> None:
    """Add one ``key.revoked`` audit row per revoked key, naming the operator only."""
    session.add_all(
        AclAuditLogRow(
            occurred_at=at,
            tenant_id=row.tenant_id,
            actor=CLI_ACTOR.principal_id,
            actor_key_id=None,
            action=AuditAction.KEY_REVOKED.value,
            target_kind=KEY_TARGET,
            target_id=row.key_id,
            details={"operator": by},
        )
        for row in revoked
    )


async def _fetch_record(sessions: SessionFactory, key_id: str) -> ApiKeyRecord | None:
    """Return the key with this ID, whatever its tenant or state, or ``None``."""
    with _store_errors():
        async with sessions() as session:
            row = await session.scalar(sa.select(AclApiKeyRow).where(AclApiKeyRow.key_id == key_id))
    return _to_record(row) if row is not None else None


@dataclass(slots=True)
class SqlApiKeyReader:
    """ApiKeyReader over ``acl_api_keys``: one primary-key lookup, never cached.

    The lookup is global by nature: the tenant is read from the record it finds,
    so it demands a platform-scoped context rather than a tenant's.

    Attributes:
        sessions: Session factory on a login that may read ``acl_api_keys``.
    """

    sessions: SessionFactory

    async def get_by_key_id(
        self, key_id: str, *, context: StorageOperationContext
    ) -> ApiKeyRecord | None:
        """Return the stored key with this ID, read from its row alone.

        Args:
            key_id: Public identifier taken from the presented key.
            context: Must be platform-scoped.

        Returns:
            The key, or ``None`` when no key has this ID.

        Raises:
            AuthStoreUnavailable: The store could not be read.
        """
        context.require_platform()
        return await _fetch_record(self.sessions, key_id)


@dataclass(slots=True)
class SqlApiKeyManager:
    """ApiKeyManager over ``acl_api_keys``; each revocation commits with its audit row.

    Store failures raise ``AuthStoreUnavailable`` like the reader. Operations on one
    tenant's keys need a context scoped to that tenant; those addressed by key ID alone
    (``get_by_key_id``, ``revoke``) need a platform-scoped one.

    Attributes:
        sessions: Session factory on the owner login.
    """

    sessions: SessionFactory

    async def get_by_key_id(
        self, key_id: str, *, context: StorageOperationContext
    ) -> ApiKeyRecord | None:
        """Return the stored key with this ID, as ``SqlApiKeyReader`` does.

        Args:
            key_id: Public identifier of the key.
            context: Must be platform-scoped.

        Returns:
            The key, or ``None`` when no key has this ID.

        Raises:
            AuthStoreUnavailable: The store could not be read.
        """
        context.require_platform()
        return await _fetch_record(self.sessions, key_id)

    async def revoke(
        self, key_id: str, *, at: datetime, by: str, reason: str, context: StorageOperationContext
    ) -> bool:
        """Revoke one key, in any tenant, unless it is already revoked.

        Args:
            key_id: Key to revoke.
            at: When the key is revoked.
            by: The operator, recorded on the key and in the audit row.
            reason: Why, recorded on the key only.
            context: Must be platform-scoped.

        Returns:
            ``True`` when revoked now, ``False`` when unknown or already revoked.

        Raises:
            AuthStoreUnavailable: The store could not be reached or written.
        """
        context.require_platform()
        with _store_errors():
            async with self.sessions.begin() as session:
                statement = _revoke_statement(at=at, by=by, reason=reason)
                revoked = (
                    await session.execute(statement.where(AclApiKeyRow.key_id == key_id))
                ).all()
                _audit_revocations(session, revoked, at=at, by=by)
        return bool(revoked)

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
        """Revoke every active key of one owner in one tenant.

        Waits for an admin change of the tenant that is still open, so a key that a
        rotation is issuing meanwhile is revoked too.

        Args:
            tenant_id: Tenant of the keys.
            owner: ``user:<user_id>``, ``group:<group_id>``, or a migrated key's old owner.
            at: When the keys are revoked; a key that expired by then is left alone.
            by: The operator, recorded on each key and in each audit row.
            reason: Why, recorded on each key only.
            context: Must be scoped to ``tenant_id``.

        Returns:
            The IDs of the keys revoked now, oldest first.

        Raises:
            AuthStoreUnavailable: The store could not be reached or written.
        """
        context.require_tenant(tenant_id)
        with _store_errors():
            async with self.sessions.begin() as session:
                await lock_tenant(session, tenant_id)
                statement = _revoke_statement(at=at, by=by, reason=reason).where(
                    AclApiKeyRow.tenant_id == tenant_id,
                    _owned_by(tenant_id, owner),
                    AclApiKeyRow.expires_at > at,
                )
                result = await session.execute(statement)
                revoked = sorted(result.all(), key=lambda row: row.created_at)
                _audit_revocations(session, revoked, at=at, by=by)
        return [row.key_id for row in revoked]

    async def list_for_tenant(
        self, tenant_id: str, *, context: StorageOperationContext
    ) -> list[ApiKeyRecord]:
        """Return every key of the tenant, newest first, ties broken by key ID.

        Args:
            tenant_id: Tenant of the keys.
            context: Must be scoped to ``tenant_id``.

        Returns:
            The keys, revoked and expired ones included.

        Raises:
            AuthStoreUnavailable: The store could not be read.
        """
        context.require_tenant(tenant_id)
        with _store_errors():
            async with self.sessions() as session:
                rows = await session.scalars(
                    sa.select(AclApiKeyRow)
                    .where(AclApiKeyRow.tenant_id == tenant_id)
                    .order_by(AclApiKeyRow.created_at.desc(), AclApiKeyRow.key_id)
                )
                return [_to_record(row) for row in rows]
