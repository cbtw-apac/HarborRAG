"""SQL implementation of the KnownTenants port."""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa

# Submitted ingestions live in the ingestion_control tables of the same database.
from harborrag_adapters.repositories.database.ingestion_control.schema import INGESTION_TASKS
from harborrag_core.schemas.storage import StorageOperationContext

from .schemas import ProjectRow, SourceRow
from .schemas_settings import SettingRevisionRow
from .session import SessionFactory
from .store_errors import store_errors


@dataclass(slots=True)
class SqlKnownTenants:
    """A tenant is known when it owns a project, a connection or a settings revision, or
    ``ingestion_tasks`` holds a task for it whatever its status.

    The first three are the rule the CLI's new-tenant question uses; the ingestion task
    keeps a tenant known after its connection is deleted. Purging a connection removes its
    tasks but never the project, so a tenant with a project stays known. Store failures
    raise ``AuthStoreUnavailable``, like the MCP key repositories. Tenant discovery is
    global, so it needs a platform-scoped context.
    """

    sessions: SessionFactory

    async def exists(self, tenant_id: str, *, context: StorageOperationContext) -> bool:
        context.require_platform()
        # Each EXISTS stops at its first row on an index that leads with tenant_id.
        known = sa.select(
            sa.or_(
                sa.exists().where(ProjectRow.tenant_id == tenant_id),
                sa.exists().where(SourceRow.tenant_id == tenant_id),
                sa.exists().where(SettingRevisionRow.tenant_id == tenant_id),
                sa.exists().where(INGESTION_TASKS.c.tenant_id == tenant_id),
            )
        )
        with store_errors("Tenant directory is unavailable"):
            async with self.sessions() as session:
                return bool(await session.scalar(known))
