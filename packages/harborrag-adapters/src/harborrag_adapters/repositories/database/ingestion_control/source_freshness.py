"""SQL implementation of the SourceFreshnessReader port over ``ingestion_tasks``.

The read crosses tenants. Hand it only to an operator surface. On Postgres the query runs
under a statement timeout, so a slow read fails instead of holding a connection.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import and_, case, column, func, select, table, text
from sqlalchemy.exc import SQLAlchemyError

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.domain.connection import REMOVED_STATUSES
from harborrag_core.ingestion.states import IngestionTaskState
from harborrag_core.ports.source_freshness import (
    UNKNOWN_CONNECTOR_TYPE,
    SourceFreshness,
    SourceFreshnessReport,
)

from .schema import INGESTION_TASKS, SOURCE_SCOPES

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.engine import RowMapping
    from sqlalchemy.ext.asyncio import AsyncEngine

_STATEMENT_TIMEOUT = text("SET LOCAL statement_timeout = '5s'")
"""Bounds the read on Postgres; SQLite has no statement timeout."""
_CONNECTIONS = table("sources", column("tenant_id"), column("source_key"), column("status"))
"""The control plane's connections, which share the database with the run history."""
_SUCCEEDED_STATES = (IngestionTaskState.COMPLETED.value, IngestionTaskState.PARTIAL.value)


class SqlSourceFreshnessReader:
    """SourceFreshnessReader backed by each source's runs in ``ingestion_tasks``.

    A source is one connection of a tenant with at least one run. A run's scope covers its
    query too, so a connection that was backfilled has several scopes: the source is
    reported under the first one registered, with the connector type of its latest run.
    A run whose ``source_scopes`` record is gone is a source of its own. A connection that
    is deleted, or being deleted, is left out, because nothing will run it again.

    Args:
        engine: Engine of the database that holds the ingestion tables.
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def source_freshness(self, *, limit: int) -> SourceFreshnessReport:
        """Read each source's last success and latest run state, stalest first.

        Args:
            limit: The most sources to return.

        Returns:
            The sources read and how many exist in all.

        Raises:
            HarborUnavailableError: The database cannot be reached, read or answer in
                five seconds.
        """
        try:
            async with self._engine.begin() as connection:
                if connection.dialect.name == "postgresql":
                    await connection.execute(_STATEMENT_TIMEOUT)
                rows = (await connection.execute(_freshness_query(limit))).mappings().all()
        except (SQLAlchemyError, OSError) as exc:
            raise HarborUnavailableError("source freshness is unavailable") from exc
        return SourceFreshnessReport(
            sources=tuple(_freshness_from_row(row) for row in rows),
            source_count=int(rows[0]["source_count"]) if rows else 0,
        )


def _freshness_query(limit: int) -> Select[tuple[object, ...]]:
    """Select each source's latest run, last success and the number of sources.

    The latest run is the last submitted, with the task ID breaking ties. The source count
    is a window over every source, so it ignores the limit.
    """
    connection = func.coalesce(SOURCE_SCOPES.c.connection_id, INGESTION_TASKS.c.source_scope_id)
    source = (INGESTION_TASKS.c.tenant_id, connection)
    runs = (
        select(
            INGESTION_TASKS.c.tenant_id,
            func.first_value(INGESTION_TASKS.c.source_scope_id)
            .over(
                partition_by=source,
                order_by=(SOURCE_SCOPES.c.created_at, INGESTION_TASKS.c.source_scope_id),
            )
            .label("source_scope_id"),
            INGESTION_TASKS.c.status,
            func.coalesce(SOURCE_SCOPES.c.connector_type, UNKNOWN_CONNECTOR_TYPE).label(
                "connector_type"
            ),
            func.row_number()
            .over(
                partition_by=source,
                order_by=(INGESTION_TASKS.c.submitted_at.desc(), INGESTION_TASKS.c.task_id.desc()),
            )
            .label("recency"),
            func.max(
                case(
                    (
                        INGESTION_TASKS.c.status.in_(_SUCCEEDED_STATES),
                        INGESTION_TASKS.c.completed_at,
                    )
                )
            )
            .over(partition_by=source)
            .label("last_success_at"),
        )
        .select_from(
            INGESTION_TASKS.outerjoin(
                SOURCE_SCOPES,
                SOURCE_SCOPES.c.source_scope_id == INGESTION_TASKS.c.source_scope_id,
            ).outerjoin(
                _CONNECTIONS,
                and_(
                    _CONNECTIONS.c.tenant_id == INGESTION_TASKS.c.tenant_id,
                    _CONNECTIONS.c.source_key == SOURCE_SCOPES.c.connection_id,
                ),
            )
        )
        .where(func.coalesce(_CONNECTIONS.c.status, "").not_in(REMOVED_STATUSES))
        .subquery("source_runs")
    )
    return (
        select(
            runs.c.tenant_id,
            runs.c.source_scope_id,
            runs.c.status,
            runs.c.last_success_at,
            runs.c.connector_type,
            func.count().over().label("source_count"),
        )
        .where(runs.c.recency == 1)
        .order_by(
            runs.c.last_success_at.asc().nulls_first(),
            runs.c.tenant_id,
            runs.c.source_scope_id,
        )
        .limit(limit)
    )


def _freshness_from_row(row: RowMapping) -> SourceFreshness:
    """Map one selected row to the port's value."""
    return SourceFreshness(
        tenant_id=str(row["tenant_id"]),
        source_scope_id=str(row["source_scope_id"]),
        connector_type=str(row["connector_type"]),
        last_success_at=row["last_success_at"],
        last_run_status=IngestionTaskState(row["status"]),
    )
