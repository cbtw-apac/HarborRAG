"""Refuses the removal of a project or source that an access grant still names.

The database keeps such a row, so without this check a removal would purge the data first
and then fail on the row.
"""

from __future__ import annotations

from harborrag_core.contracts.errors import HarborInUseError
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.project import Project
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId

from .connection_models import GrantsNaming


async def refuse_if_granted(grants_naming: GrantsNaming | None, item: Connection | Project) -> None:
    """Refuse while a grant names the connection's source, or the project or its sources.

    Args:
        grants_naming: Names the grants; ``None`` when no access store is wired, which
            skips the check.
        item: The connection to purge or the project to delete.

    Raises:
        HarborInUseError: Grants name it; ``details["grant_ids"]`` lists them.
        HarborAuthorizationUnavailableError: The grants could not be read.
    """
    if grants_naming is None:
        return
    tenant_id = TenantId(item.tenant_id)
    if isinstance(item, Project):
        named = "this project or one of its sources"
        grant_ids = await grants_naming(tenant_id, project_id=ProjectId(item.id))
    else:
        named = "this connection's source"
        grant_ids = await grants_naming(
            tenant_id, project_id=ProjectId(item.project_id), source_id=SourceId(item.id)
        )
    if grant_ids:
        raise HarborInUseError(
            f"an access grant still names {named}; revoke it first",
            details={"grant_ids": list(grant_ids)},
        )
