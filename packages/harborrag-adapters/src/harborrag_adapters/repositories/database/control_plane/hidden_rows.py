"""Count the control-plane rows that no listing shows.

A listing skips such a row, so one bad row cannot hide the others. The read crosses tenants:
hand it only to an operator's tool, such as ``harborrag doctor``, never to a reader tool.
"""

from __future__ import annotations

from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_adapters.repositories.database.ingestion_control.schema import INGESTION_TASKS
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.domain.hidden_rows import HiddenRows
from harborrag_core.domain.validation import WILDCARD_TENANT_ID
from harborrag_core.schemas.storage import StorageOperationContext

from .connections import LIVE_CONNECTION
from .mapping import connection_to_domain, project_to_domain
from .schemas import ProjectRow, SourceRow
from .schemas_settings import SettingRevisionRow
from .session import SessionFactory


async def count_hidden_rows(
    sessions: SessionFactory, context: StorageOperationContext
) -> tuple[HiddenRows, ...]:
    """Count the hidden projects, connections, settings revisions and ingestions.

    Projects and connections are read and mapped as their listings do, so a row counts as
    invalid exactly when a listing skips it, and a deleted connection never does. The other
    two tables are only checked for tenant ``*``.

    Args:
        sessions: Sessions of the control database.
        context: A platform-scoped context, because the read covers every tenant.

    Returns:
        One entry per table with a hidden row; empty when every row can be listed.

    Raises:
        HarborUnavailableError: The database cannot be reached or read.
    """
    context.require_platform()
    try:
        async with sessions() as session:
            counted = (
                HiddenRows(
                    ProjectRow.__tablename__,
                    wildcard=await _in_wildcard(session, ProjectRow.tenant_id),
                    invalid=await _invalid(session, ProjectRow, project_to_domain),
                ),
                HiddenRows(
                    SourceRow.__tablename__,
                    wildcard=await _in_wildcard(session, SourceRow.tenant_id),
                    invalid=await _invalid(
                        session, SourceRow, connection_to_domain, LIVE_CONNECTION
                    ),
                ),
                HiddenRows(
                    SettingRevisionRow.__tablename__,
                    wildcard=await _in_wildcard(session, SettingRevisionRow.tenant_id),
                ),
                HiddenRows(
                    INGESTION_TASKS.name,
                    wildcard=await _in_wildcard(session, INGESTION_TASKS.c.tenant_id),
                ),
            )
    except (SQLAlchemyError, OSError) as error:
        raise HarborUnavailableError("the stored rows could not be read") from error
    return tuple(rows for rows in counted if rows.wildcard or rows.invalid)


async def _in_wildcard(session: AsyncSession, tenant_id: sa.ColumnExpressionArgument[str]) -> int:
    """Count the rows of the column's table that are stored in tenant ``*``."""
    count = await session.scalar(
        sa.select(sa.func.count(tenant_id)).where(sa.literal(WILDCARD_TENANT_ID) == tenant_id)
    )
    return count or 0


async def _invalid[RowT: (ProjectRow, SourceRow)](
    session: AsyncSession,
    row_type: type[RowT],
    to_domain: Callable[[RowT], object],
    *listed: sa.ColumnElement[bool],
) -> int:
    """Count the rows outside tenant ``*`` that a listing reads, by ``listed``, and skips."""
    rows = await session.scalars(
        sa.select(row_type).where(row_type.tenant_id != WILDCARD_TENANT_ID, *listed)
    )
    return sum(not _maps(row, to_domain) for row in rows)


def _maps[RowT](row: RowT, to_domain: Callable[[RowT], object]) -> bool:
    """Whether the row passes its record's validation, by the errors a listing skips."""
    try:
        to_domain(row)
    except (TypeError, ValueError):
        return False
    return True
