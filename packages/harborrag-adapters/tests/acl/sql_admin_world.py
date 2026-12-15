"""The canary corpus behind ``SqlAccessAdminStore``, with the SQL reader to see its effects.

The store writes through the owner's engine, as production's owner login does. The audit
rows and row counts are read through the same engine, so they still work after
``break_store`` points the store at an unreachable database.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
)
from harborrag_adapters.repositories.database.control_plane.schemas import Base
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclApiKeyRow,
    AclAuditLogRow,
    AclGrantRow,
    AclGroupMembershipRow,
    AclGroupRow,
    AclUserRow,
    TenantRow,
)
from harborrag_core.schemas.ids import ApiKeyId, GroupId, TenantId, UserId
from harborrag_core.security.canary_corpus import CANARY_ISSUED_AT
from harborrag_core.security.grants import Grant

from .sql_world import BROKEN_STORE_DSN, SqlCanaryWorld

ACCESS_TABLE_ROWS: Mapping[str, type[Base]] = {
    "tenants": TenantRow,
    "acl_users": AclUserRow,
    "acl_groups": AclGroupRow,
    "acl_group_memberships": AclGroupMembershipRow,
    "acl_grants": AclGrantRow,
    "acl_api_keys": AclApiKeyRow,
    "acl_audit_log": AclAuditLogRow,
}
"""The seven access tables, by name, as ``row_counts`` reports them."""

AUDIT_COLUMNS = (
    AclAuditLogRow.occurred_at,
    AclAuditLogRow.tenant_id,
    AclAuditLogRow.actor,
    AclAuditLogRow.actor_key_id,
    AclAuditLogRow.action,
    AclAuditLogRow.target_kind,
    AclAuditLogRow.target_id,
    AclAuditLogRow.details,
)
"""The audit columns ``audit_rows`` returns, the same ones the in-memory world returns."""


def _unreachable_dsn(engine: AsyncEngine) -> str:
    """Return a database of the same dialect that no connection can open.

    On SQLite the file would sit under the database file itself, which is no directory.
    """
    if engine.dialect.name == "sqlite":
        database = engine.url.database
        assert database is not None
        return f"sqlite+aiosqlite:///{Path(database) / 'unreachable.db'}"
    return BROKEN_STORE_DSN


class SqlAdminWorld:
    """``AdminWorld`` over ``SqlAccessAdminStore``, seeded with the canary corpus.

    Args:
        canary: The seeded corpus, with its reader open.
        owner: Engine with write access; the store and the controls run on it.
    """

    def __init__(self, canary: SqlCanaryWorld, owner: AsyncEngine) -> None:
        self._canary = canary
        self._owner = owner
        self._store = SqlAccessAdminStore(create_session_factory(owner))
        self._broken: AsyncEngine | None = None

    @property
    def store(self) -> SqlAccessAdminStore:
        """The admin store under test."""
        return self._store

    @property
    def reader(self) -> SqlPermissionReader:
        """The SQL reader over the same database."""
        return self._canary.reader

    @property
    def raw_keys(self) -> Mapping[str, str]:
        """The raw key of each key name."""
        return self._canary.raw_keys

    def user_id(self, name: str) -> UserId:
        """Return the ID of the user who owns the personal key ``name``."""
        return self._canary.user_id(name)

    def group_id(self, name: str) -> GroupId:
        """Return the ID of the group ``name``."""
        return self._canary.group_id(name)

    def key_id(self, name: str) -> ApiKeyId:
        """Return the ID of the key ``name``."""
        return self._canary.key_id(name)

    async def audit_rows(self, tenant_id: TenantId) -> list[Mapping[str, object]]:
        """Return the tenant's audit rows by ``audit_id``, oldest first."""
        statement = (
            sa.select(*AUDIT_COLUMNS)
            .where(AclAuditLogRow.tenant_id == tenant_id)
            .order_by(AclAuditLogRow.audit_id)
        )
        async with self._owner.connect() as connection:
            rows = (await connection.execute(statement)).mappings().all()
        return [dict(row) for row in rows]

    async def row_counts(self) -> Mapping[str, int]:
        """Return the row count of each access table, in one statement."""
        counts = [
            sa.select(sa.func.count()).select_from(row).scalar_subquery().label(name)
            for name, row in ACCESS_TABLE_ROWS.items()
        ]
        async with self._owner.connect() as connection:
            row = (await connection.execute(sa.select(*counts))).mappings().one()
        return dict(row)

    async def seed_grant(self, grant: Grant) -> None:
        """Store a grant without the checks and the audit row of a change."""
        async with self._owner.begin() as connection:
            await connection.execute(
                sa.insert(AclGrantRow).values(
                    grant_id=grant.grant_id,
                    group_id=grant.group_id,
                    tenant_id=grant.target.tenant_id,
                    project_id=grant.target.project_id,
                    source_id=grant.target.source_id,
                    all_tenants=grant.target.all_tenants,
                    role=grant.role.value,
                    created_at=CANARY_ISSUED_AT,
                    created_by="seed",
                )
            )

    async def break_store(self) -> None:
        """Point the store at a database of the same dialect that refuses every connection."""
        self._broken = create_control_plane_engine(_unreachable_dsn(self._owner))
        self._store = SqlAccessAdminStore(create_session_factory(self._broken))

    async def close(self) -> None:
        """Dispose of the reader's and the broken store's engines; the owner's is the caller's."""
        await self._canary.close()
        if self._broken is not None:
            await self._broken.dispose()
