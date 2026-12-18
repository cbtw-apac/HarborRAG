"""In-process schedule operations.

Each operation checks the caller's role, then makes one schedule-service call. The
transport sets status codes and headers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_app.operations.contract import OPERATIONS
from harborrag_app.operations.etags import Preconditions, etag, version_from_etag
from harborrag_app.operations.results import Accepted, Saved, Tagged
from harborrag_app.operations.schemas.connections import IngestionOut
from harborrag_app.operations.schemas.schedules import (
    ScheduleCreateRequest,
    ScheduleListQuery,
    ScheduleOut,
    SchedulePage,
    SchedulePatchRequest,
    SchedulePauseRequest,
)
from harborrag_app.operations.scope import ConnectionRef, Scope
from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.domain.schedule import ScheduleFilter, ScheduleState
from harborrag_runtime.application.control_plane.schedule_models import (
    ScheduleKey,
    ScheduleQuery,
    ScheduleWrite,
    SourceSchedulePatch,
)

if TYPE_CHECKING:
    from harborrag_runtime.application.composition.service import AppService


class ScheduleOps:
    """The schedule operations of ``LocalOperations``.

    ``LocalOperations`` sets ``_app_service``, whose schedule service runs them.
    """

    _app_service: AppService

    async def list_schedules(self, scope: Scope, query: ScheduleListQuery) -> SchedulePage:
        """List the tenant's schedules, newest first, each with its latest slot.

        Args:
            scope: Caller and tenant.
            query: Filters, ``cursor`` and page size.

        Returns:
            One page and the cursor of the next, ``None`` on the last page.

        Raises:
            HarborValidationError: ``connection_ref`` is malformed or names another project
                than ``project_id``, or ``cursor`` is malformed.
        """
        scope.require(OPERATIONS["list_schedules"].role)
        page = await self._app_service.schedule_service.page(
            scope.tenant_id,
            ScheduleQuery(filters=_schedule_filter(query), limit=query.limit, cursor=query.cursor),
        )
        return SchedulePage.model_validate(page)

    async def get_schedule(self, scope: Scope, schedule_id: str) -> Tagged[ScheduleOut]:
        """Read one schedule with its last 20 slots.

        Args:
            scope: Caller and tenant.
            schedule_id: The schedule to read.

        Returns:
            The schedule and its ETag.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
        """
        scope.require(OPERATIONS["get_schedule"].role)
        view, version = await self._app_service.schedule_service.get(
            ScheduleKey(scope.tenant_id, schedule_id)
        )
        return Tagged(ScheduleOut.model_validate(view), etag(version))

    async def create_schedule(
        self, scope: Scope, body: ScheduleCreateRequest
    ) -> Saved[ScheduleOut]:
        """Create the one schedule of a source, under an ID the server derives from it.

        Args:
            scope: Caller and tenant; the caller is recorded as the author.
            body: The source, its cron and time zone, and the mode and overlap policy.

        Returns:
            The stored schedule, its ETag, and ``created`` set.

        Raises:
            SourceNotFoundError: The source's project or connection does not exist.
            SourceScheduleExistsError: The source already has a schedule.
            HarborValidationError: The cron or time zone breaks a timetable rule.
            ConnectionUnavailableError: The connection is being deleted.
        """
        scope.require(OPERATIONS["create_schedule"].role)
        view, version = await self._app_service.schedule_service.create(
            scope.tenant_id, _source_write(body), actor=scope.actor
        )
        return Saved(ScheduleOut.model_validate(view), etag(version), True)

    async def patch_schedule(
        self,
        scope: Scope,
        schedule_id: str,
        body: SchedulePatchRequest,
        *,
        preconditions: Preconditions,
    ) -> Tagged[ScheduleOut]:
        """Change a schedule's cron, time zone, mode or overlap policy; the rest stays.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
            HarborValidationError: The changed timetable breaks a timetable rule.
            HarborPreconditionFailedError: ``If-Match`` does not hold.
        """
        scope.require(OPERATIONS["patch_schedule"].role)
        view, version = await self._app_service.schedule_service.patch(
            ScheduleKey(scope.tenant_id, schedule_id),
            SourceSchedulePatch(
                cron=body.cron,
                timezone=body.timezone,
                mode=body.mode,
                if_running=body.overlap_policy,
            ),
            actor=scope.actor,
            expected_version=version_from_etag(preconditions.if_match),
        )
        return Tagged(ScheduleOut.model_validate(view), etag(version))

    async def delete_schedule(self, scope: Scope, schedule_id: str) -> None:
        """Remove a schedule and its timer; a run it started keeps going.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
        """
        scope.require(OPERATIONS["delete_schedule"].role)
        await self._app_service.schedule_service.delete(ScheduleKey(scope.tenant_id, schedule_id))

    async def pause_schedule(
        self, scope: Scope, schedule_id: str, body: SchedulePauseRequest | None
    ) -> Tagged[ScheduleOut]:
        """Pause a schedule; pausing a paused one returns it unchanged.

        Args:
            scope: Caller and tenant; the caller is recorded as who paused it.
            schedule_id: The schedule to pause.
            body: The pause's reason; ``None`` or no reason records a default one.

        Returns:
            The paused schedule and its ETag.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
        """
        scope.require(OPERATIONS["pause_schedule"].role)
        view, version = await self._app_service.schedule_service.pause(
            ScheduleKey(scope.tenant_id, schedule_id),
            reason=body.reason if body is not None else None,
            actor=scope.actor,
        )
        return Tagged(ScheduleOut.model_validate(view), etag(version))

    async def resume_schedule(self, scope: Scope, schedule_id: str) -> Tagged[ScheduleOut]:
        """Resume a schedule and clear its failure count.

        Returns:
            The resumed schedule and its ETag.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
        """
        scope.require(OPERATIONS["resume_schedule"].role)
        view, version = await self._app_service.schedule_service.resume(
            ScheduleKey(scope.tenant_id, schedule_id), actor=scope.actor
        )
        return Tagged(ScheduleOut.model_validate(view), etag(version))

    async def trigger_schedule(self, scope: Scope, schedule_id: str) -> Accepted[IngestionOut]:
        """Start one run now with the schedule's input; the run acts as the schedule.

        Args:
            scope: Caller and tenant.
            schedule_id: The schedule whose input the run takes.

        Returns:
            The queued run and the path that follows it.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
            UnknownReferenceError: The project or the connection no longer exists.
            HarborAlreadyRunningError: The connection already has a run in progress.
            ConnectionUnavailableError: The connection is being deleted.
        """
        scope.require(OPERATIONS["trigger_schedule"].role)
        ingestion = await self._app_service.schedule_service.trigger(
            ScheduleKey(scope.tenant_id, schedule_id)
        )
        return Accepted(
            IngestionOut.model_validate(ingestion),
            f"/v1/admin/ingestions/{ingestion['ingestion_id']}",
        )


def _source_write(body: ScheduleCreateRequest) -> ScheduleWrite:
    """Build the service's write from a ``POST`` body; ``source_id`` names the connection."""
    return ScheduleWrite(
        project_id=body.project_id,
        connection_id=body.source_id,
        mode=body.mode,
        description=body.description,
        cron=body.cron,
        timezone=body.timezone,
        if_running=body.overlap_policy,
    )


def _schedule_filter(query: ScheduleListQuery) -> ScheduleFilter:
    """Build the list filters from ``connection_ref``, ``project_id``, ``source_id``, state.

    Raises:
        HarborValidationError: ``connection_ref`` is malformed, or names another project or
            source than ``project_id`` or ``source_id``; or ``enabled`` contradicts ``state``.
    """
    project_id, connection_id = query.project_id, query.source_id
    if query.connection_ref is not None:
        ref = _connection_ref(query.connection_ref)
        project_id = _agree(project_id, ref.project_id)
        connection_id = _agree(connection_id, ref.connection_id)
    return ScheduleFilter(
        project_id=project_id,
        connection_id=connection_id,
        operation=query.operation,
        state=_state(query),
        due_before=query.due_before,
    )


def _agree(given: str | None, parsed: str) -> str:
    """Return the value ``connection_ref`` names, refusing a filter that names another.

    Raises:
        HarborValidationError: ``given`` is set and differs from ``parsed``.
    """
    if given is not None and given != parsed:
        raise HarborValidationError(
            "connection_ref names another project or source than the filters next to it",
            {"field": "connection_ref"},
        )
    return parsed


def _state(query: ScheduleListQuery) -> ScheduleState | None:
    """Return the state the ``state`` and ``enabled`` filters select together.

    Raises:
        HarborValidationError: ``enabled`` contradicts ``state``.
    """
    if query.enabled is None:
        return query.state
    enabled_state: ScheduleState = "active" if query.enabled else "paused"
    if query.state is not None and query.state != enabled_state:
        raise HarborValidationError("enabled contradicts state", {"field": "enabled"})
    return enabled_state


def _connection_ref(value: str) -> ConnectionRef:
    """Parse ``project_id/connection_id``.

    Raises:
        HarborValidationError: ``value`` is not ``project_id/connection_id``.
    """
    try:
        return ConnectionRef.parse(value)
    except ValueError as error:
        raise HarborValidationError(str(error), {"field": "connection_ref"}) from error
