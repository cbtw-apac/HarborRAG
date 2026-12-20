"""The lock that makes access changes of one tenant take turns."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from .schemas_access import TenantRow

_SQLITE = "sqlite"


async def lock_tenant(session: AsyncSession, tenant_id: str) -> bool:
    """Hold the tenant's row until the transaction ends, so its access changes take turns.

    A change that reads what it depends on after this call sees every earlier change of the
    tenant, and no later one can commit before it. On PostgreSQL the lock is ``FOR NO KEY
    UPDATE``, which does not block a foreign key check on the row. SQLite has no row lock:
    an update that changes nothing takes its single writer lock before anything is read.

    Args:
        session: Session inside the change's transaction.
        tenant_id: Tenant to lock.

    Returns:
        ``False`` when the tenant has no ``tenants`` row, so nothing was locked.
    """
    in_tenant = TenantRow.tenant_id == tenant_id
    statement: sa.Select[tuple[str]] | sa.sql.dml.ReturningUpdate[tuple[str]]
    if session.get_bind().dialect.name == _SQLITE:
        statement = (
            sa.update(TenantRow)
            .where(in_tenant)
            .values(tenant_id=tenant_id)
            .returning(TenantRow.tenant_id)
            .execution_options(synchronize_session=False)
        )
    else:
        statement = sa.select(TenantRow.tenant_id).where(in_tenant).with_for_update(key_share=True)
    return (await session.execute(statement)).first() is not None
