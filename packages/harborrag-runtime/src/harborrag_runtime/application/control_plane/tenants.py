"""Which tenants hold data in the control plane.

``tenants_with_data`` and ``hidden_rows`` read across every tenant, so only trusted system
callers such as ``harborrag doctor`` use them. ``tenant_has_data`` looks
into one tenant and checks no role.
"""

from __future__ import annotations

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.domain.hidden_rows import HiddenRows
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_runtime.composition import ControlPlaneRepositories


async def tenants_with_data(control_plane: ControlPlaneRepositories) -> list[str]:
    """List the tenants that own a project or a connection, across the whole install.

    Args:
        control_plane: Repositories to read without a tenant scope.

    Returns:
        Each tenant ID once, in code point order.
    """
    projects = await control_plane.projects.list(tenant_ids=None)
    connections, _ = await control_plane.connections.list(tenant_ids=None)
    owners = {project.tenant_id for project in projects}
    owners.update(connection.tenant_id for connection in connections)
    return sorted(owners)


async def hidden_rows(control_plane: ControlPlaneRepositories) -> tuple[HiddenRows, ...]:
    """Count the stored rows that no listing shows, across the whole install.

    2.0 let a caller store rows in tenant ``*``, which no tenant record accepts now, and a
    row can fail its record's validation in any tenant. ``tenants_with_data`` leaves both
    out. Other tables, such as chat sessions, are not read, so an empty answer does not
    prove that none holds a ``*`` row.

    Args:
        control_plane: Repositories to read without a tenant scope.

    Returns:
        One entry per table that holds a hidden row.

    Raises:
        HarborUnavailableError: The control plane cannot count hidden rows, or the database
            cannot be read.
    """
    count = control_plane.hidden_rows
    if count is None:
        raise HarborUnavailableError("the hidden rows cannot be counted here")
    context = StorageOperationContext.platform("doctor", operation_kind="tenant.hidden_rows")
    return await count(context)


async def tenant_has_data(control_plane: ControlPlaneRepositories, tenant_id: str) -> bool:
    """Whether the tenant holds a project, a connection or a saved settings revision.

    The project repository lists a tenant's projects without a page limit, so that read
    still loads each project row; the connection and settings reads are single-row.

    Args:
        control_plane: Repositories to read.
        tenant_id: Tenant to look into.

    Returns:
        ``False`` only when the tenant has no project, no connection and settings revision 0.

    Raises:
        HarborUnavailableError: No settings store is configured and the tenant has no project
            or connection.
    """
    scope = frozenset({tenant_id})
    if await control_plane.projects.list(tenant_ids=scope):
        return True
    connections, _ = await control_plane.connections.list(tenant_ids=scope, limit=1)
    if connections:
        return True
    store = control_plane.config_store
    if store is None:
        raise HarborUnavailableError("settings store is not configured")
    return await store.latest_revision(tenant_id) > 0
