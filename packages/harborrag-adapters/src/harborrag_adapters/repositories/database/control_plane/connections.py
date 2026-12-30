"""SQLAlchemy ``ConnectionRepositoryPort`` over the ``sources`` table.

Writes are compare-and-swap, advancing ``version`` exactly once per overwrite. A swap
also checks the status it may write over, because ``set_status`` leaves ``version``
alone: a revival needs the row still ``deleted`` and an overwrite needs it live, so a
removal that claims the row first wins. The attention-first listing is shared with the
in-memory fake. A listing skips a row that fails connection validation and logs its
ID, so one bad row cannot hide the others. A row with status ``deleted`` is hidden from
every read except a list of that status.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborImmutableFieldError,
    HarborPreconditionFailedError,
)
from harborrag_core.domain.connection import (
    ATTENTION_STATUSES,
    KEPT_SOURCE_TYPE_REFUSAL,
    Connection,
    ConnectionPutOutcome,
    ConnectionStatus,
)
from harborrag_core.domain.connection_paging import (
    attention_rank,
    decode_connection_cursor,
    encode_connection_cursor,
)
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot

from .mapping import connection_to_domain, utc_now
from .schemas import ConnectionRevisionRow, SourceRow
from .schemas_schedules import ScheduleRow
from .session import SessionFactory

logger = logging.getLogger("harborrag.adapters.control_plane.connections")

_ATTENTION_RANK = sa.case((SourceRow.status.in_(sorted(ATTENTION_STATUSES)), 0), else_=1)
LIVE_CONNECTION = SourceRow.status != "deleted"
"""Leaves out a connection deleted without a purge, whose row stays."""
_REVIVABLE: frozenset[ConnectionStatus] = frozenset({"deleted"})
_OVERWRITABLE: frozenset[ConnectionStatus] = frozenset({"active", "needs_reauth", "error"})
_ACTIVE_SCHEDULE = sa.exists().where(
    ScheduleRow.tenant_id == SourceRow.tenant_id,
    ScheduleRow.project_id == SourceRow.project_id,
    ScheduleRow.connection_id == SourceRow.connection_id,
    ScheduleRow.paused_at.is_(None),
)


@dataclass(slots=True)
class SqlConnectionRepository:
    """ConnectionRepositoryPort over the sources table."""

    sessions: SessionFactory

    async def get(
        self, *, tenant_id: str, project_id: str, connection_id: str
    ) -> Connection | None:
        """One connection by its public identity, or None."""
        return await self._one(
            SourceRow.tenant_id == tenant_id,
            SourceRow.project_id == project_id,
            SourceRow.connection_id == connection_id,
        )

    async def get_by_source_key(self, *, tenant_id: str, source_key: str) -> Connection | None:
        """One connection by ``source_key``, or None."""
        return await self._one(
            SourceRow.tenant_id == tenant_id,
            SourceRow.source_key == source_key,
        )

    async def get_by_id(
        self, connection_pk: str, *, tenant_ids: frozenset[str] | None
    ) -> Connection | None:
        """One connection by internal id within ``tenant_ids``, or None."""
        conditions = [SourceRow.id == connection_pk]
        if tenant_ids is not None:
            conditions.append(SourceRow.tenant_id.in_(tenant_ids))
        return await self._one(*conditions)

    async def list(  # noqa: PLR0913 - mirrors the port's filters
        self,
        *,
        tenant_ids: frozenset[str] | None,
        project_id: str | None = None,
        source_type: str | None = None,
        status: ConnectionStatus | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        scheduled: bool | None = None,
    ) -> tuple[list[Connection], str | None]:
        """Connections needing attention first, then by project and ``connection_id``.

        ``scheduled`` is checked inside the query, before the page is cut.
        """
        statement = (
            sa.select(SourceRow)
            .where(
                *_matching(
                    tenant_ids=tenant_ids,
                    project_id=project_id,
                    source_type=source_type,
                    status=status,
                    scheduled=scheduled,
                )
            )
            .order_by(_ATTENTION_RANK, SourceRow.project_id, SourceRow.connection_id)
        )
        if cursor is not None:
            statement = statement.where(_after(*decode_connection_cursor(cursor)))
        if limit is not None:
            statement = statement.limit(limit + 1)
        async with self.sessions() as session:
            rows = list(await session.scalars(statement))
        page_rows = rows if limit is None else rows[:limit]
        page = [connection for row in page_rows if (connection := _listed(row)) is not None]
        if limit is None or len(rows) <= limit:
            return page, None
        last = page_rows[-1]
        return page, encode_connection_cursor(
            (attention_rank(last.status), last.project_id, last.connection_id)
        )

    async def put(
        self,
        connection: Connection,
        *,
        expected_version: int | None = None,
        expected_status: ConnectionStatus | None = None,
        create_only: bool = False,
    ) -> tuple[Connection, ConnectionPutOutcome]:
        """Create, revive or overwrite a connection under the port's precondition rules."""
        try:
            async with self.sessions.begin() as session:
                row = await session.scalar(
                    sa.select(SourceRow).where(
                        SourceRow.tenant_id == connection.tenant_id,
                        SourceRow.project_id == connection.project_id,
                        SourceRow.connection_id == connection.connection_id,
                    )
                )
                if row is None or row.status == "deleted":
                    if expected_version is not None or expected_status is not None:
                        raise HarborPreconditionFailedError("connection does not exist")
                    if row is not None:
                        _refuse_source_type_change(row, connection)
                        revived = await _swap(session, row, connection, from_statuses=_REVIVABLE)
                        return revived, "created"
                    row = _new_row(connection)
                    session.add(row)
                    await session.flush()
                    return connection_to_domain(row), "created"
                if create_only:
                    raise HarborPreconditionFailedError("connection already exists")
                if expected_version is not None and expected_version != row.version:
                    raise HarborPreconditionFailedError("connection version does not match")
                updated = await _swap(
                    session,
                    row,
                    connection,
                    from_statuses=_OVERWRITABLE,
                    expected_status=expected_status,
                )
                return updated, "overwritten"
        except IntegrityError as error:
            raise _integrity_conflict(create_only=create_only) from error

    async def set_status(  # noqa: PLR0913 - status plus its guard
        self,
        *,
        tenant_id: str,
        source_key: str,
        status: ConnectionStatus,
        detail: dict[str, Any] | None = None,
        only_from: frozenset[ConnectionStatus] | None = None,
    ) -> bool:
        """Record a status change without touching ``version``; reaches deleted rows too."""
        statement = sa.update(SourceRow).where(
            SourceRow.tenant_id == tenant_id, SourceRow.source_key == source_key
        )
        if only_from is not None:
            statement = statement.where(SourceRow.status.in_(sorted(only_from)))
        async with self.sessions.begin() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(statement.values(status=status, status_detail=detail)),
            )
        return bool(result.rowcount)

    async def delete(
        self,
        *,
        tenant_id: str,
        project_id: str,
        connection_id: str,
        only_from: frozenset[ConnectionStatus] | None = None,
    ) -> None:
        """Remove the row, only while its status is in ``only_from`` when that is set."""
        statement = sa.delete(SourceRow).where(
            SourceRow.tenant_id == tenant_id,
            SourceRow.project_id == project_id,
            SourceRow.connection_id == connection_id,
        )
        if only_from is not None:
            statement = statement.where(SourceRow.status.in_(sorted(only_from)))
        async with self.sessions.begin() as session:
            await session.execute(statement)

    async def _one(self, *conditions: sa.ColumnElement[bool]) -> Connection | None:
        """Return the single row matching ``conditions`` as a domain object, unless deleted."""
        async with self.sessions() as session:
            row = await session.scalar(sa.select(SourceRow).where(LIVE_CONNECTION, *conditions))
            return connection_to_domain(row) if row is not None else None


@dataclass(slots=True)
class SqlConnectionRevisionRepository:
    """ConnectionRevisionRepositoryPort over the connection_revisions table."""

    sessions: SessionFactory

    async def save(self, snapshot: ConnectionSnapshot) -> None:
        """Insert the snapshot once; a second save of the same fingerprint is a no-op."""
        row = ConnectionRevisionRow(
            tenant_id=snapshot.tenant_id,
            fingerprint=snapshot.fingerprint,
            source_key=snapshot.source_key,
            snapshot_json=snapshot.to_json(),
            secret_refs=snapshot.secret_refs,
            created_at=utc_now(),
        )
        try:
            async with self.sessions.begin() as session:
                if await session.get(ConnectionRevisionRow, (row.tenant_id, row.fingerprint)):
                    return
                session.add(row)
        except IntegrityError:
            return

    async def get(self, *, tenant_id: str, fingerprint: str) -> ConnectionSnapshot | None:
        """The snapshot with this fingerprint in the tenant, or None."""
        async with self.sessions() as session:
            row = await session.get(ConnectionRevisionRow, (tenant_id, fingerprint))
            return ConnectionSnapshot.from_json(row.snapshot_json) if row else None

    async def list_for_source(self, *, tenant_id: str, source_key: str) -> list[ConnectionSnapshot]:
        """Every stored snapshot of one connection, oldest first."""
        statement = (
            sa.select(ConnectionRevisionRow)
            .where(
                ConnectionRevisionRow.tenant_id == tenant_id,
                ConnectionRevisionRow.source_key == source_key,
            )
            .order_by(ConnectionRevisionRow.created_at, ConnectionRevisionRow.fingerprint)
        )
        async with self.sessions() as session:
            rows = await session.scalars(statement)
            return [ConnectionSnapshot.from_json(row.snapshot_json) for row in rows]

    async def delete_for_source(self, *, tenant_id: str, source_key: str) -> None:
        """Delete every stored snapshot of one connection; deleting none is a no-op."""
        async with self.sessions.begin() as session:
            await session.execute(
                sa.delete(ConnectionRevisionRow).where(
                    ConnectionRevisionRow.tenant_id == tenant_id,
                    ConnectionRevisionRow.source_key == source_key,
                )
            )


def _listed(row: SourceRow) -> Connection | None:
    """Map a listed row; log and skip one that fails connection validation."""
    try:
        return connection_to_domain(row)
    except (TypeError, ValueError) as error:
        logger.warning(
            "Skipping a connection row that fails validation "
            "connection_pk=%s tenant_id=%s error_type=%s",
            row.id,
            row.tenant_id,
            type(error).__name__,
        )
        return None


def _matching(
    *,
    tenant_ids: frozenset[str] | None,
    project_id: str | None,
    source_type: str | None,
    status: ConnectionStatus | None,
    scheduled: bool | None,
) -> list[sa.ColumnElement[bool]]:
    """Return one condition per set list filter; without a status, deleted rows are left out."""
    conditions: list[sa.ColumnElement[bool]] = [
        LIVE_CONNECTION if status is None else SourceRow.status == status
    ]
    if tenant_ids is not None:
        conditions.append(SourceRow.tenant_id.in_(tenant_ids))
    if project_id is not None:
        conditions.append(SourceRow.project_id == project_id)
    if source_type is not None:
        conditions.append(SourceRow.source_type == source_type)
    if scheduled is not None:
        conditions.append(_ACTIVE_SCHEDULE if scheduled else ~_ACTIVE_SCHEDULE)
    return conditions


def _after(rank: int, project_id: str, connection_id: str) -> sa.ColumnElement[bool]:
    """Keyset predicate for rows strictly after ``(rank, project_id, connection_id)``."""
    return sa.or_(
        _ATTENTION_RANK > rank,
        sa.and_(_ATTENTION_RANK == rank, SourceRow.project_id > project_id),
        sa.and_(
            _ATTENTION_RANK == rank,
            SourceRow.project_id == project_id,
            SourceRow.connection_id > connection_id,
        ),
    )


def _new_row(connection: Connection) -> SourceRow:
    """Map a new connection onto a fresh row at version 1."""
    return SourceRow(
        id=connection.id,
        tenant_id=connection.tenant_id,
        project_id=connection.project_id,
        connection_id=connection.connection_id,
        source_key=connection.source_key,
        source_type=connection.source_type,
        name=connection.name,
        credentials=dict(connection.credentials),
        config_json=dict(connection.config),
        tuning=dict(connection.tuning),
        secret_refs=list(connection.secret_refs),
        schedule=connection.schedule,
        status=connection.status,
        status_detail=connection.status_detail,
        version=1,
        created_by=connection.created_by,
        updated_by=connection.updated_by,
        created_at=connection.created_at,
        updated_at=connection.updated_at,
    )


def _refuse_source_type_change(row: SourceRow, connection: Connection) -> None:
    """Refuse to revive a deleted connection as another source type."""
    if row.source_type != connection.source_type:
        raise HarborImmutableFieldError(KEPT_SOURCE_TYPE_REFUSAL, field="source_type")


async def _swap(
    session: AsyncSession,
    row: SourceRow,
    connection: Connection,
    *,
    from_statuses: frozenset[ConnectionStatus],
    expected_status: ConnectionStatus | None = None,
) -> Connection:
    """Overwrite mutable columns only while the version and a status in ``from_statuses`` hold.

    Worker health and removal transitions do not advance the version, so
    ``expected_status`` guards against them as well.

    Args:
        session: Transaction the write joins.
        row: The row as read in that transaction.
        connection: The values to write.
        from_statuses: Statuses the row may have; a removal's ``deleting`` is never one.
        expected_status: The one status of ``from_statuses`` the row must have, on the
            same internal id; the stored detail stays when the status does not change.

    Returns:
        The stored connection.

    Raises:
        HarborPreconditionFailedError: Another write or a removal changed the row first.
    """
    read_version = row.version
    statement = sa.update(SourceRow).where(
        SourceRow.id == row.id,
        SourceRow.version == read_version,
        SourceRow.status.in_(sorted(from_statuses)),
    )
    if expected_status is not None:
        statement = statement.where(
            SourceRow.status == expected_status, SourceRow.id == connection.id
        )
    result = cast(
        CursorResult[Any],
        await session.execute(
            statement.values(
                source_type=connection.source_type,
                name=connection.name,
                credentials=dict(connection.credentials),
                config_json=dict(connection.config),
                tuning=dict(connection.tuning),
                secret_refs=list(connection.secret_refs),
                schedule=connection.schedule,
                status=connection.status,
                status_detail=SourceRow.status_detail
                if expected_status == connection.status
                else connection.status_detail,
                version=read_version + 1,
                updated_by=connection.updated_by,
                updated_at=connection.updated_at,
            ).execution_options(synchronize_session=False)
        ),
    )
    if result.rowcount != 1:
        raise HarborPreconditionFailedError("connection changed during the write")
    await session.refresh(row)
    return connection_to_domain(row)


def _integrity_conflict(*, create_only: bool) -> HarborConflictError:
    """Map a unique-constraint race to the error the caller can act on."""
    if create_only:
        return HarborPreconditionFailedError("connection already exists")
    return HarborConflictError("connection identity or source_key is already used in this tenant")
