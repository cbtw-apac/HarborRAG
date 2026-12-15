"""One pass over a connection that is being removed: its schedules, data, secrets and row.

``ConnectionService`` claims the connection and starts the pass; ``RemovalHold`` keeps
the pass alone on the connection while it runs.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final

from harborrag_core.base import utc_now
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.job import Job, JobStatus
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_runtime.composition import ControlPlaneRepositories

from .connection_models import ConnectionKey, GrantsNaming
from .grant_guard import refuse_if_granted
from .removal_hold import RemovalFailure, RemovalHold, removal_error

if TYPE_CHECKING:
    from harborrag_runtime.composition.connection_removal import ConnectionRemoval

logger = logging.getLogger("harborrag.runtime.application.control_plane.removal_pass")

DELETE_CONNECTION_JOB: Final = "delete_connection"
"""The job type of one connection's removal; a project cascade has a job of its own."""


@dataclass(frozen=True, slots=True)
class RemovalPass:
    """The stores one removal pass clears and the job it reports to.

    Args:
        control_plane: Repositories that hold the connection and the job.
        stores: Returns the stores a connection removal clears.
        schedule_removal: Removes a connection's schedules before its data; ``None``
            when nothing schedules connections.
        grants_naming: Names the access grants on a source, so a purge they would block
            stops before anything is removed; ``None`` when no access store is wired.
    """

    control_plane: ControlPlaneRepositories
    stores: Callable[[], ConnectionRemoval]
    schedule_removal: Callable[[ConnectionKey], Awaitable[None]] | None
    grants_naming: GrantsNaming | None

    async def run(
        self, connection: Connection, *, hold: RemovalHold, purge: bool, failure: RemovalFailure
    ) -> None:
        """Run the pass under ``hold`` and record its outcome on the job.

        A connection removed as part of a project cascade leaves the project's
        job running; only the project removal finishes it.

        Args:
            connection: The connection to remove; the pass re-reads its row.
            hold: The pass's hold on the connection.
            purge: Also drop the connection's Postgres history and its row.
            failure: What a failed pass does with the row.
        """
        jobs = self.control_plane.jobs
        current = await hold.current()
        if current is None:
            _log_stopped("control_plane.connection_removal_skipped", connection, hold)
            return
        job = await jobs.get(hold.job_id, tenant_ids=frozenset({current.tenant_id}))
        try:
            removed = await self._remove(current, hold=hold, purge=purge)
        except Exception as error:  # noqa: BLE001 - logged and recorded on the job
            log_failure(
                logger,
                "control_plane.connection_removal_failed",
                error,
                FailureKind.EXPECTED,
                job_id=hold.job_id,
                tenant_id=current.tenant_id,
                connection_id=current.connection_id,
            )
            if failure is RemovalFailure.RESTORE:
                await hold.run(lambda: hold.retire_row(current, purge=False))
            if job is None:
                return
            if job.job_type == DELETE_CONNECTION_JOB:
                await jobs.save(finished_job(job, "failed", removal_error(error)))
            else:
                await jobs.save(replace(job, last_error=removal_error(error)))
            return
        if not removed:
            _log_stopped("control_plane.connection_removal_released", current, hold)
            return
        if job is not None and job.job_type == DELETE_CONNECTION_JOB:
            await jobs.save(finished_job(job, "succeeded"))

    async def _remove(self, connection: Connection, *, hold: RemovalHold, purge: bool) -> bool:
        """Run each removal step under ``hold``; False when the hold is lost on the way.

        A purge asks about grants first: one added since the request would keep the row
        after its data is gone.
        """
        steps: tuple[Callable[[], Awaitable[object]], ...] = (
            lambda: self._refuse_if_purge_is_blocked(connection, purge=purge),
            lambda: self._remove_schedules(connection),
            lambda: self.stores().remove(
                tenant_id=connection.tenant_id, source_key=connection.source_key, purge=purge
            ),
            lambda: hold.retire_secrets(connection),
            lambda: hold.retire_row(connection, purge=purge),
        )
        for step in steps:
            if not await hold.run(step):
                return False
        return True

    async def _refuse_if_purge_is_blocked(self, connection: Connection, *, purge: bool) -> None:
        """Raise ``HarborInUseError`` when a grant names the source of a row to delete."""
        if purge:
            await refuse_if_granted(self.grants_naming, connection)

    async def _remove_schedules(self, connection: Connection) -> None:
        """Remove the connection's schedules first, so no slot starts a run during removal."""
        if self.schedule_removal is not None:
            await self.schedule_removal(
                ConnectionKey(connection.tenant_id, connection.project_id, connection.connection_id)
            )


def _log_stopped(event: str, connection: Connection, hold: RemovalHold) -> None:
    """Log a removal pass that did not run to the end because it lacked the hold."""
    log_event(
        logger,
        event,
        job_id=hold.job_id,
        tenant_id=connection.tenant_id,
        connection_id=connection.connection_id,
    )


def finished_job(job: Job, status: JobStatus, error: str | None = None) -> Job:
    """Return ``job`` marked finished with ``status``."""
    return replace(job, status=status, finished_at=utc_now(), last_error=error)
