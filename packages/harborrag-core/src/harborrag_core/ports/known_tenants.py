"""Which tenants HarborRAG knows about, for refusing a mistyped tenant ID.

There is no tenant registry: a tenant is known once it holds something an operator put
there. ``KnownTenants`` hides that rule so a registry can replace it later without
touching its callers. It is not ``tenant_directory.TenantDirectory``, which lists the
tenants that own content for the MCP server's tenant listing.
"""

from __future__ import annotations

from typing import Protocol

from harborrag_core.schemas.storage import StorageOperationContext


class KnownTenants(Protocol):
    """Answers whether a tenant ID names a tenant that already exists."""

    async def exists(self, tenant_id: str, *, context: StorageOperationContext) -> bool:
        """Whether ``tenant_id`` holds a project, a connection or saved settings, or has had
        an ingestion submitted.

        Deleting or purging one connection leaves the tenant known while anything else of
        it remains. Tenant discovery is global by nature, so ``context`` must be
        platform-scoped.
        """
        ...
