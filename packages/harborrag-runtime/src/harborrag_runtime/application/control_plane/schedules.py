"""Schedules that run a connection operation on a timetable, and the slots they fire.

The stored schedule is the source of truth and the timer only fires slots, so a slot
whose schedule is missing or paused does nothing. Every slot and ``trigger`` starts
its run through ``IngestionStarter``, the code path behind ``POST
/v1/admin/ingestions``, acting as the schedule.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Final

from harborrag_core.base import utc_now
from harborrag_core.config_store.durations import parse_iso8601_duration_seconds
from harborrag_core.config_store.registry import SchedulesGroup
from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborPreconditionFailedError,
    HarborUnavailableError,
    HarborValidationError,
    ScheduleIdTakenError,
    ScheduleNotFoundError,
    SourceNotFoundError,
    SourceScheduleExistsError,
    UnknownReferenceError,
)
from harborrag_core.domain.schedule import (
    RECENT_SLOT_LIMIT,
    SYSTEM_PAUSER,
    EndedRun,
    Schedule,
    SchedulePause,
    ScheduleSlot,
    SlotReason,
)
from harborrag_core.ingestion import IngestionTask
from harborrag_core.ports.control_plane import ScheduleRepositoryPort
from harborrag_engine.control_plane.connection_views import ANY_VERSION, ingestion_status
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.ingestion.connections import (
    ConnectionNotFoundError,
    ConnectionUnavailableError,
    being_deleted,
    refuse_if_deleting,
)
from harborrag_runtime.observability.schedule_metrics import (
    SCHEDULE_SLOT_METRICS,
    ScheduleSlotMetrics,
)
from harborrag_runtime.scheduling.validation import min_cron_gap_seconds

from ..ingestion.starter import IngestionStarter
from .connection_models import ConnectionKey, ConnectionRuns
from .schedule_models import (
    ScheduleKey,
    ScheduleQuery,
    ScheduleTimers,
    ScheduleWrite,
    SlotAttempt,
    SlotStart,
    SourceSchedulePatch,
    WriteConditions,
    source_schedule_id,
)
from .schedule_rules import (
    catch_up_window_seconds,
    parse_timetable,
    patched_write,
    schedule_from,
)
from .schedule_settings import read_schedule_settings
from .schedule_views import schedule_view

logger = logging.getLogger("harborrag.runtime.application.control_plane.schedules")

SCHEDULE_ACTOR_TYPE: Final = "schedule"
DEFAULT_PAUSE_REASON: Final = "Paused by an operator"
_ENDED_STATUSES: Final = frozenset({"succeeded", "failed", "cancelled"})
_TIMER_SYNC_ROUNDS: Final = 3


class ConnectionScheduleService:
    """The schedule use cases behind ``/v1/admin/schedules`` and the slots they fire.

    Args:
        control_plane: Control-plane repositories; reads ``schedules``, ``projects``,
            ``connections`` and ``config``.
        runs: Run registry, for the status of the runs slots started.
        starter: Starts ingestions through the ``POST /v1/admin/ingestions`` path.
        timers: Returns the engine that fires each schedule's slots.
        slot_metrics: Counts every recorded slot; the process-wide counter by default.
    """

    def __init__(
        self,
        *,
        control_plane: Callable[[], ControlPlaneRepositories],
        runs: Callable[[], Awaitable[ConnectionRuns]],
        starter: IngestionStarter,
        timers: Callable[[], Awaitable[ScheduleTimers]],
        slot_metrics: ScheduleSlotMetrics = SCHEDULE_SLOT_METRICS,
    ) -> None:
        self._control_plane = control_plane
        self._runs = runs
        self._starter = starter
        self._timers = timers
        self._slot_metrics = slot_metrics

    async def page(self, tenant_id: str, query: ScheduleQuery) -> dict[str, Any]:
        """Return a page of the tenant's schedules, newest first, each with its latest slot.

        Args:
            tenant_id: Tenant whose schedules are listed.
            query: Filters, page size and cursor.

        Returns:
            The schedule views as ``items``, and ``next_cursor``, ``None`` on the last page.

        Raises:
            HarborValidationError: ``query.cursor`` is malformed.
        """
        schedules, next_cursor = await self._schedules().page(
            tenant_id=tenant_id, filters=query.filters, limit=query.limit, cursor=query.cursor
        )
        return {
            "items": await self._views(tenant_id, schedules, slot_limit=1),
            "next_cursor": next_cursor,
        }

    async def get(self, key: ScheduleKey) -> tuple[dict[str, Any], int]:
        """Return a schedule with its last 20 slots, and its version.

        Args:
            key: The schedule to read.

        Returns:
            The schedule view and its version.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
        """
        schedule = await self._require(key)
        (view,) = await self._views(key.tenant_id, [schedule], slot_limit=RECENT_SLOT_LIMIT)
        return view, schedule.version

    async def put(
        self, key: ScheduleKey, write: ScheduleWrite, *, actor: str, conditions: WriteConditions
    ) -> tuple[dict[str, Any], int, bool]:
        """Create or overwrite a schedule, setting its timer before storing it.

        The timer is set first, so a timer engine that cannot be reached leaves the
        stored schedule as it was. When the store then refuses or fails the write, the
        timer is set back before the error is raised. Once the schedule is stored, the
        call no longer fails on the timer engine: the timer is set again from whatever
        is stored, so a write or a delete that raced this one never leaves the timer out
        of step, and a failure to do so is only logged, since the timer already holds
        this write. The connection is then checked again in case its removal began
        meanwhile. An overwrite keeps the schedule's pause, failure count and slots.

        Args:
            key: The schedule to write.
            write: Its configuration.
            actor: Subject recorded as the author.
            conditions: ``If-Match`` and ``If-None-Match`` preconditions.

        Returns:
            The schedule view, its new version, and whether this call created it.

        Raises:
            HarborValidationError: A field breaks a timetable rule, or the connection
                already has ``schedules.max_per_connection`` schedules.
            UnknownReferenceError: The project or the connection does not exist.
            ConnectionUnavailableError: The connection is being deleted.
            ScheduleIdTakenError: ``create_only`` and the schedule exists.
            HarborPreconditionFailedError: ``expected_version`` does not hold.
            ScheduleNotFoundError: A delete that raced this call removed the schedule.
            HarborUnavailableError: The timer engine cannot be reached.
        """
        settings = await self._settings(key.tenant_id)
        timetable = parse_timetable(
            write, min_interval_seconds=parse_iso8601_duration_seconds(settings.min_interval)
        )
        await self._check_connection(key, write, max_per_connection=settings.max_per_connection)
        current = await self._schedules().get(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
        expected_version = _expected_version(current, conditions)
        schedule = schedule_from(key, write, timetable, actor=actor)
        window = catch_up_window_seconds(
            catch_up=write.catch_up, period_seconds=timetable.period_seconds
        )
        next_run_at = await (await self._timers()).put(
            replace(schedule, paused=current.paused if current is not None else None),
            catch_up_window_seconds=window,
        )
        try:
            _, created = await self._schedules().put(
                schedule, expected_version=expected_version, create_only=conditions.create_only
            )
        except BaseException:
            await self._undo_timer(key, current)
            raise
        await self._schedules().set_next_run_at(
            tenant_id=key.tenant_id, schedule_id=key.schedule_id, next_run_at=next_run_at
        )
        await self._sync_timer_quietly(key)
        await self._remove_if_connection_gone(key, write)
        view, version = await self.get(key)
        return view, version, created

    async def create(
        self, tenant_id: str, write: ScheduleWrite, *, actor: str
    ) -> tuple[dict[str, Any], int]:
        """Create the one schedule of a source, under an ID derived from the source.

        The listing check refuses a source that already has a schedule under any ID,
        such as one made through ``PUT``. The derived ID then makes a race between two
        creates for one source end with the second refused, since only one can take the
        ID. A source that does not exist is refused before anything is stored.

        Returns:
            The schedule view and its version.

        Raises:
            SourceScheduleExistsError: The source already has a schedule.
            SourceNotFoundError: The source's project or connection does not exist.
            HarborValidationError: A field breaks a timetable rule.
            ConnectionUnavailableError: The connection is being deleted.
            HarborUnavailableError: The timer engine cannot be reached.
        """
        source = f"{write.project_id}/{write.connection_id}"
        existing = await self._schedules().list_for_connection(
            tenant_id=tenant_id, project_id=write.project_id, connection_id=write.connection_id
        )
        if existing:
            raise SourceScheduleExistsError(
                f"source {source!r} already has schedule {existing[0].schedule_id!r}",
                details={"schedule_id": existing[0].schedule_id},
            )
        key = ScheduleKey(tenant_id, source_schedule_id(write.project_id, write.connection_id))
        try:
            view, version, _ = await self.put(
                key, write, actor=actor, conditions=WriteConditions(create_only=True)
            )
        except UnknownReferenceError as error:
            raise SourceNotFoundError(f"source {source!r} not found") from error
        except ScheduleIdTakenError as error:
            raise SourceScheduleExistsError(f"source {source!r} already has a schedule") from error
        return view, version

    async def patch(
        self,
        key: ScheduleKey,
        changes: SourceSchedulePatch,
        *,
        actor: str,
        expected_version: int | None,
    ) -> tuple[dict[str, Any], int]:
        """Change a schedule's cron, time zone, mode or overlap policy, keeping the rest.

        The stored schedule is read, the changed fields are applied, and the result goes
        through ``put``, so every timetable rule and the timer are checked as for a
        ``PUT``. A cron replaces an interval. A pause, the failure count and the slots
        stay as they are.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
            HarborValidationError: The changed timetable breaks a rule.
            HarborPreconditionFailedError: ``expected_version`` does not hold.
        """
        current = await self._require(key)
        _expected_version(current, WriteConditions(expected_version=expected_version))
        view, version, _ = await self.put(
            key,
            patched_write(current, changes),
            actor=actor,
            conditions=WriteConditions(expected_version=current.version),
        )
        return view, version

    async def delete(self, key: ScheduleKey) -> None:
        """Remove a schedule's timer, then the schedule; a run it started keeps going.

        Args:
            key: The schedule to remove.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
            HarborUnavailableError: The timer engine cannot be reached.
        """
        await self._require(key)
        await self._remove(key)

    async def pause(
        self, key: ScheduleKey, *, reason: str | None, actor: str
    ) -> tuple[dict[str, Any], int]:
        """Pause a schedule; pausing a paused one returns it unchanged.

        A run in progress keeps going.

        Args:
            key: The schedule to pause.
            reason: Why it is paused; without one a standard text is stored.
            actor: Subject recorded as the one who paused it.

        Returns:
            The schedule view and its version.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
            HarborUnavailableError: The timer engine cannot be reached.
        """
        pause = SchedulePause(reason=reason or DEFAULT_PAUSE_REASON, by=actor, at=utc_now())
        stored = await self._set_paused(key, pause, actor=actor)
        note = stored.paused.reason if stored.paused is not None else pause.reason
        await (await self._timers()).pause(key.tenant_id, key.schedule_id, note=note)
        (view,) = await self._views(key.tenant_id, [stored], slot_limit=RECENT_SLOT_LIMIT)
        return view, stored.version

    async def resume(self, key: ScheduleKey, *, actor: str) -> tuple[dict[str, Any], int]:
        """Resume a schedule and clear its failure count; resuming an active one changes nothing.

        The timer is set again from the stored schedule, which recreates one that went
        missing, for example after a Temporal namespace reset.

        Args:
            key: The schedule to resume.
            actor: Subject recorded as the author of the change.

        Returns:
            The schedule view and its version.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
            HarborUnavailableError: The timer engine cannot be reached.
        """
        await self._set_paused(key, None, actor=actor)
        await self._sync_timer(key)
        return await self.get(key)

    async def trigger(self, key: ScheduleKey) -> dict[str, Any]:
        """Start one run now with the schedule's input, even while it is paused.

        The slot is recorded as manual, and the run's outcome counts toward the
        auto-pause. Once the run is started the call no longer fails: a slot that
        cannot be stored, or a run that cannot be followed, is only logged.

        Args:
            key: The schedule whose input the run uses.

        Returns:
            The queued run as the spec's ``Ingestion`` object.

        Raises:
            ScheduleNotFoundError: No such schedule in the tenant.
            UnknownReferenceError: The project or the connection no longer exists.
            HarborAlreadyRunningError: The connection already has a run.
            ConnectionUnavailableError: The connection is being deleted.
        """
        schedule = await self._require(key)
        ingestion = await self._start(schedule)
        ingestion_id = str(ingestion["ingestion_id"])
        await self._record_manual_quietly(
            schedule, ingestion_id, started_at=ingestion.get("created_at")
        )
        try:
            await (await self._timers()).follow(key.tenant_id, key.schedule_id, ingestion_id)
        except HarborUnavailableError:
            logger.exception(
                "Could not follow a triggered run; its outcome will not count toward the "
                "auto-pause schedule_id=%s ingestion_id=%s",
                key.schedule_id,
                ingestion_id,
            )
        return ingestion

    async def remove_for_connection(self, key: ConnectionKey) -> None:
        """Remove every schedule of a connection before its data goes; safe to repeat.

        Args:
            key: The connection being removed.

        Raises:
            HarborUnavailableError: The timer engine cannot be reached.
        """
        repository = self._control_plane().schedules
        if repository is None:
            return
        for schedule in await repository.list_for_connection(
            tenant_id=key.tenant_id, project_id=key.project_id, connection_id=key.connection_id
        ):
            await self._remove(ScheduleKey(schedule.tenant_id, schedule.schedule_id))
            logger.info(
                "Removed a schedule of a deleted connection schedule_id=%s",
                schedule.schedule_id,
            )

    async def run_slot(
        self,
        key: ScheduleKey,
        *,
        due_at: datetime,
        attempt: SlotAttempt = SlotAttempt.DUE,
        fired_at: datetime | None = None,
    ) -> SlotStart:
        """Run one slot: start the schedule's operation or record why it did not start.

        A slot that comes while the connection has a run is skipped, or with
        ``if_running: queue`` waits when no other slot does. A waiting slot that
        finds the connection busy again keeps waiting without a new record. Once its
        schedule is deleted it is ignored, also when another schedule has the ID by then.
        A due slot that fires later than its catch-up window and jitter allow, as after an
        outage of every API replica, is ignored without a record. A slot whose run the
        connection's stored settings refuse is skipped with no reason and counts as a
        failed run toward ``pause_after_failures``.

        Args:
            key: The schedule whose slot came due.
            due_at: When the slot came due.
            attempt: ``DUE`` when the slot comes due, ``AFTER_WAIT`` once the run it
                waited for ended.
            fired_at: When a worker picked the slot up; ``None`` skips the lateness check.

        Returns:
            What the slot did and the run involved.
        """
        schedule = await self._schedules().get(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
        if (
            schedule is None
            or schedule.paused is not None
            or (attempt is SlotAttempt.AFTER_WAIT and _took_over_the_id(schedule, due_at))
        ):
            await self._release_queue(key, due_at, attempt)
            return SlotStart("ignored")
        if attempt is SlotAttempt.DUE and _fired_too_late(schedule, due_at, fired_at):
            logger.info(
                "Schedule slot fired after its catch-up window schedule_id=%s",
                schedule.schedule_id,
            )
            return SlotStart("ignored")
        if not (await self._settings(key.tenant_id)).enabled:
            await self._release_queue(key, due_at, attempt)
            return await self._skip(schedule, due_at, "disabled_by_setting", None)
        try:
            ingestion = await self._start(schedule)
        except HarborAlreadyRunningError as error:
            return await self._busy(schedule, due_at, _blocking_run(error), attempt)
        except ConnectionUnavailableError:
            await self._release_queue(key, due_at, attempt)
            return await self._skip(schedule, due_at, "connection_deleting", None)
        except (UnknownReferenceError, ConnectionNotFoundError):
            await self._release_queue(key, due_at, attempt)
            return await self._skip(schedule, due_at, "reference_not_found", None)
        except HarborValidationError as error:
            await self._release_queue(key, due_at, attempt)
            return await self._refused(schedule, due_at, error)
        await self._release_queue(key, due_at, attempt)
        return await self._started(
            schedule,
            due_at,
            str(ingestion["ingestion_id"]),
            started_at=ingestion.get("created_at"),
        )

    async def settle_failed_slot(self, key: ScheduleKey, *, due_at: datetime) -> SlotStart:
        """Record a slot whose ``run_slot`` failed, as after an outage; safe to repeat.

        The start can fail after it registered its run, which recovery then starts, so
        such a run is recorded as the slot's own. Without one the slot is skipped with
        ``start_failed``, which does not count toward ``pause_after_failures``, because
        an outage says nothing about the connection. The slot then gives back the waiting
        place it may hold, since nothing waits for its turn any more. Recording comes
        first: a start still running cannot take the place for a recorded slot. A slot
        whose schedule was deleted is not recorded, also when another schedule has the ID.

        Args:
            key: The schedule whose slot came due.
            due_at: When the slot came due.

        Returns:
            What the slot turned out to have done.
        """
        schedule = await self._schedules().get(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
        if schedule is None or _took_over_the_id(schedule, due_at):
            await self.release_waiting_slot(key, due_at)
            return SlotStart("ignored")
        recent = await self._schedules().recent_slots(
            tenant_id=key.tenant_id, schedule_ids=[key.schedule_id], limit=RECENT_SLOT_LIMIT
        )
        slots = recent.get(key.schedule_id, [])
        start = _recorded_start(slots, due_at)
        if start is None:
            run = await self._run_since(schedule, due_at)
            if run is not None and run.task_id in {slot.ingestion_id for slot in slots}:
                run = None
            start = (
                await self._skip(schedule, due_at, "start_failed", None)
                if run is None
                else await self._started(schedule, due_at, run.task_id, started_at=run.submitted_at)
            )
        await self.release_waiting_slot(key, due_at)
        return start

    async def refresh_next_run(self, key: ScheduleKey) -> None:
        """Store when the schedule's next slot fires, as its timer reports it."""
        next_run_at = await (await self._timers()).next_run_at(key.tenant_id, key.schedule_id)
        await self._schedules().set_next_run_at(
            tenant_id=key.tenant_id, schedule_id=key.schedule_id, next_run_at=next_run_at
        )

    async def run_ended(self, key: ScheduleKey, ingestion_id: str) -> bool:
        """Return whether a run has ended; a run that no longer exists has."""
        task = await (await self._runs()).get(ingestion_id)
        return (
            task is None
            or task.request.get("tenant_id") != key.tenant_id
            or ingestion_status(task.status) in _ENDED_STATUSES
        )

    async def finish_run(self, key: ScheduleKey, ingestion_id: str) -> None:
        """Count a finished run toward the auto-pause, pausing the schedule at its limit.

        A failed run adds one to ``consecutive_failures``, a successful run resets it,
        and a cancelled run leaves it. So does a run submitted before the schedule was
        created: it belongs to a deleted schedule with the same ID. Reaching
        ``pause_after_failures`` pauses the schedule as ``system``. Safe to repeat: a run is
        counted once, and a repeat still pauses the schedule when the first call counted the
        run but failed before it could.
        """
        task = await (await self._runs()).get(ingestion_id)
        if task is None or task.request.get("tenant_id") != key.tenant_id:
            return
        status = ingestion_status(task.status)
        if status not in {"succeeded", "failed"} or task.submitted_at is None:
            return
        await self._count_run(
            key,
            failed=status == "failed",
            category=_error_category(task),
            run=EndedRun(ingestion_id, task.submitted_at, task.completed_at),
        )

    async def _count_run(
        self, key: ScheduleKey, *, failed: bool, category: str, run: EndedRun | None
    ) -> None:
        """Count a run's outcome and pause the schedule as ``system`` at its failure limit.

        The timer is paused after the stored schedule, also when an earlier call already
        stored the pause, because that call may have failed to reach the timer.
        """
        failures = await self._schedules().record_run_outcome(
            tenant_id=key.tenant_id,
            schedule_id=key.schedule_id,
            failed=failed,
            run=run,
        )
        schedule = await self._schedules().get(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
        if schedule is None or not failed or not _reached_failure_limit(schedule, failures):
            return
        if schedule.paused is None:
            reason = f"Paused after {failures} failed runs in a row ({category})"
            pause = SchedulePause(reason=reason, by=SYSTEM_PAUSER, at=utc_now())
            schedule = await self._set_paused(key, pause, actor=SYSTEM_PAUSER)
            logger.warning(
                "Schedule paused after failed runs schedule_id=%s failures=%d",
                key.schedule_id,
                failures,
            )
        if schedule.paused is not None and schedule.paused.by == SYSTEM_PAUSER:
            await (await self._timers()).pause(
                key.tenant_id, key.schedule_id, note=schedule.paused.reason
            )

    async def _refused(
        self, schedule: Schedule, due_at: datetime, error: HarborValidationError
    ) -> SlotStart:
        """Record a slot whose run the connection refused, and count it as a failed run.

        The refusal has no run to count once by. It needs none: a slot's start is never
        repeated, and settling a failed one does not count it.
        """
        logger.warning(
            "Schedule slot could not start a run schedule_id=%s error_type=%s",
            schedule.schedule_id,
            type(error).__name__,
        )
        start = await self._skip(schedule, due_at, None, None)
        await self._count_run(
            ScheduleKey(schedule.tenant_id, schedule.schedule_id),
            failed=True,
            category=str(getattr(error, "error_code", None) or "validation_error"),
            run=None,
        )
        return start

    async def release_waiting_slot(self, key: ScheduleKey, due_at: datetime | None) -> None:
        """Give back the waiting place of the slot due at ``due_at``, so a later one may wait.

        ``None`` gives back only a place that names no slot, as releases before 2.1.0 did.
        """
        await self._schedules().release_queue(
            tenant_id=key.tenant_id, schedule_id=key.schedule_id, due_at=due_at
        )

    async def _start(self, schedule: Schedule) -> dict[str, Any]:
        """Start the schedule's ingestion through the ``POST /v1/admin/ingestions`` path."""
        return await self._starter.start(
            ConnectionKey(schedule.tenant_id, schedule.project_id, schedule.connection_id),
            actor=schedule.schedule_id,
            actor_type=SCHEDULE_ACTOR_TYPE,
            mode=schedule.mode,
            item_refs=(),
            updated_after=None,
        )

    async def _started(
        self, schedule: Schedule, due_at: datetime, run_id: str, *, started_at: datetime | None
    ) -> SlotStart:
        """Record a slot that started ``run_id``, submitted at ``started_at``."""
        await self._record(
            schedule,
            ScheduleSlot(due_at=due_at, outcome="started", ingestion_id=run_id),
            started_at=started_at,
        )
        return SlotStart("started", run_id)

    async def _run_since(self, schedule: Schedule, due_at: datetime) -> IngestionTask | None:
        """Return the connection's latest run when this schedule submitted it since ``due_at``."""
        connection = await self._control_plane().connections.get(
            tenant_id=schedule.tenant_id,
            project_id=schedule.project_id,
            connection_id=schedule.connection_id,
        )
        if connection is None:
            return None
        run = await (await self._runs()).latest_for_connection(
            tenant_id=schedule.tenant_id, connection_id=connection.source_key
        )
        if run is None or run.submitted_at is None or run.submitted_at < due_at:
            return None
        starter = (run.request.get("actor_type"), run.request.get("actor"))
        return run if starter == (SCHEDULE_ACTOR_TYPE, schedule.schedule_id) else None

    async def _busy(
        self, schedule: Schedule, due_at: datetime, blocking: str | None, attempt: SlotAttempt
    ) -> SlotStart:
        """Queue or skip a slot that found the connection with a run."""
        if attempt is SlotAttempt.AFTER_WAIT:
            return SlotStart("queued", blocking)
        if schedule.if_running == "queue" and await self._schedules().claim_queue(
            tenant_id=schedule.tenant_id, schedule_id=schedule.schedule_id, due_at=due_at
        ):
            await self._record_waiting(schedule, due_at, blocking)
            return SlotStart("queued", blocking)
        return await self._skip(schedule, due_at, "already_running", blocking)

    async def _record_waiting(
        self, schedule: Schedule, due_at: datetime, blocking: str | None
    ) -> None:
        """Record a slot that waits; give its place back when the record cannot be written."""
        slot = ScheduleSlot(
            due_at=due_at, outcome="queued", reason="already_running", ingestion_id=blocking
        )
        try:
            await self._record(schedule, slot)
        except BaseException:
            await self.release_waiting_slot(
                ScheduleKey(schedule.tenant_id, schedule.schedule_id), due_at
            )
            raise

    async def _skip(
        self,
        schedule: Schedule,
        due_at: datetime,
        reason: SlotReason | None,
        blocking: str | None,
    ) -> SlotStart:
        """Record a skipped slot."""
        await self._record(
            schedule,
            ScheduleSlot(due_at=due_at, outcome="skipped", reason=reason, ingestion_id=blocking),
        )
        logger.info("Schedule slot skipped schedule_id=%s reason=%s", schedule.schedule_id, reason)
        return SlotStart("skipped", blocking)

    async def _record(
        self, schedule: Schedule, slot: ScheduleSlot, *, started_at: datetime | None = None
    ) -> None:
        """Store the slot, then count it by outcome and reason."""
        await self._schedules().record_slot(
            tenant_id=schedule.tenant_id,
            schedule_id=schedule.schedule_id,
            slot=slot,
            started_at=started_at,
        )
        self._slot_metrics.record(slot)

    async def _record_manual_quietly(
        self, schedule: Schedule, ingestion_id: str, *, started_at: datetime | None
    ) -> None:
        """Record the slot of a triggered run; a failed write is logged, not raised."""
        slot = ScheduleSlot(
            due_at=utc_now(), outcome="started", manual=True, ingestion_id=ingestion_id
        )
        try:
            await self._record(schedule, slot, started_at=started_at)
        except Exception:
            logger.exception(
                "Could not record the slot of a triggered run schedule_id=%s ingestion_id=%s",
                schedule.schedule_id,
                ingestion_id,
            )

    async def _release_queue(
        self, key: ScheduleKey, due_at: datetime, attempt: SlotAttempt
    ) -> None:
        """Let a later slot wait once this one, which waited, is done."""
        if attempt is SlotAttempt.AFTER_WAIT:
            await self.release_waiting_slot(key, due_at)

    async def _sync_timer(self, key: ScheduleKey) -> None:
        """Set the timer to the stored schedule, or remove it when nothing is stored.

        A write that lands meanwhile moves the stored version, so the timer is set again
        until the version stops moving and the last write wins.
        """
        schedules = self._schedules()
        stored = await schedules.get(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
        for _ in range(_TIMER_SYNC_ROUNDS):
            if stored is None:
                await (await self._timers()).delete(key.tenant_id, key.schedule_id)
                return
            await self._put_timer(stored, period_seconds=_period_seconds(stored))
            current = await schedules.get(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
            if current is not None and current.version == stored.version:
                return
            stored = current

    async def _sync_timer_quietly(self, key: ScheduleKey) -> None:
        """Set the timer from the stored schedule; an unreachable engine is logged, not raised."""
        try:
            await self._sync_timer(key)
        except HarborUnavailableError:
            logger.exception(
                "Could not set a schedule's timer from the stored schedule schedule_id=%s",
                key.schedule_id,
            )

    async def _undo_timer(self, key: ScheduleKey, before: Schedule | None) -> None:
        """Set the timer back after a failed write, leaving the write's own error to raise.

        The timer follows the stored schedule when the store answers. Otherwise it goes
        back to the schedule read before the write, or is removed when there was none.
        """
        try:
            await self._sync_timer(key)
            return
        except Exception:  # noqa: BLE001 - logged; the write's own error is raised
            logger.warning(
                "Could not read a schedule to set its timer back schedule_id=%s",
                key.schedule_id,
                exc_info=True,
            )
        try:
            timers = await self._timers()
            if before is None:
                await timers.delete(key.tenant_id, key.schedule_id)
                return
            window = catch_up_window_seconds(
                catch_up=before.catch_up, period_seconds=_period_seconds(before)
            )
            await timers.put(before, catch_up_window_seconds=window)
        except Exception:
            logger.exception(
                "Could not set a schedule's timer back after a failed write schedule_id=%s",
                key.schedule_id,
            )

    async def _remove_if_connection_gone(self, key: ScheduleKey, write: ScheduleWrite) -> None:
        """Remove a schedule just written for a connection that is gone or being deleted.

        The schedule is removed even when its timer cannot be: the timer's slots then
        find no schedule and do nothing, and the log names it for an operator.

        Args:
            key: The schedule that was written.
            write: What was written, which names the connection.

        Raises:
            UnknownReferenceError: The connection no longer exists.
            ConnectionUnavailableError: The connection is being deleted.
        """
        connection = await self._control_plane().connections.get(
            tenant_id=key.tenant_id, project_id=write.project_id, connection_id=write.connection_id
        )
        if connection is not None and connection.status != "deleting":
            return
        try:
            await (await self._timers()).delete(key.tenant_id, key.schedule_id)
        except HarborUnavailableError:
            logger.exception(
                "Could not remove the timer of a schedule written for a removed connection "
                "tenant_id=%s schedule_id=%s",
                key.tenant_id,
                key.schedule_id,
            )
        await self._schedules().delete(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
        if connection is None:
            raise UnknownReferenceError(
                f"connection {write.connection_id!r} not found", {"field": "input.connection_id"}
            )
        raise being_deleted(connection)

    async def _put_timer(self, schedule: Schedule, *, period_seconds: int) -> None:
        """Set the timer to one stored schedule and store its next slot time."""
        window = catch_up_window_seconds(catch_up=schedule.catch_up, period_seconds=period_seconds)
        next_run_at = await (await self._timers()).put(schedule, catch_up_window_seconds=window)
        await self._schedules().set_next_run_at(
            tenant_id=schedule.tenant_id,
            schedule_id=schedule.schedule_id,
            next_run_at=next_run_at,
        )

    async def _remove(self, key: ScheduleKey) -> None:
        await (await self._timers()).delete(key.tenant_id, key.schedule_id)
        await self._schedules().delete(tenant_id=key.tenant_id, schedule_id=key.schedule_id)

    async def _set_paused(
        self, key: ScheduleKey, pause: SchedulePause | None, *, actor: str
    ) -> Schedule:
        stored = await self._schedules().set_paused(
            tenant_id=key.tenant_id, schedule_id=key.schedule_id, paused=pause, actor=actor
        )
        if stored is None:
            raise ScheduleNotFoundError(f"schedule {key.schedule_id!r} not found")
        return stored

    async def _check_connection(
        self, key: ScheduleKey, write: ScheduleWrite, *, max_per_connection: int
    ) -> None:
        """Refuse a missing or deleting connection, or one with too many schedules."""
        control_plane = self._control_plane()
        tenants = frozenset({key.tenant_id})
        if await control_plane.projects.get(write.project_id, tenant_ids=tenants) is None:
            raise UnknownReferenceError(
                f"project {write.project_id!r} not found", {"field": "input.project_id"}
            )
        connection = await control_plane.connections.get(
            tenant_id=key.tenant_id, project_id=write.project_id, connection_id=write.connection_id
        )
        if connection is None:
            raise UnknownReferenceError(
                f"connection {write.connection_id!r} not found", {"field": "input.connection_id"}
            )
        refuse_if_deleting(connection)
        others = [
            schedule
            for schedule in await self._schedules().list_for_connection(
                tenant_id=key.tenant_id,
                project_id=write.project_id,
                connection_id=write.connection_id,
            )
            if schedule.schedule_id != key.schedule_id
        ]
        if len(others) >= max_per_connection:
            raise HarborValidationError(
                "the connection has too many schedules",
                {
                    "errors": [
                        {
                            "field": "input.connection_id",
                            "issue": f"the connection already has {len(others)} schedules, "
                            "the most schedules.max_per_connection allows",
                        }
                    ]
                },
            )

    async def _require(self, key: ScheduleKey) -> Schedule:
        schedule = await self._schedules().get(tenant_id=key.tenant_id, schedule_id=key.schedule_id)
        if schedule is None:
            raise ScheduleNotFoundError(f"schedule {key.schedule_id!r} not found")
        return schedule

    async def _views(
        self, tenant_id: str, schedules: Sequence[Schedule], *, slot_limit: int
    ) -> list[dict[str, Any]]:
        """Build each schedule's view with its newest slots and their runs' status."""
        slots = await self._schedules().recent_slots(
            tenant_id=tenant_id,
            schedule_ids=[schedule.schedule_id for schedule in schedules],
            limit=slot_limit,
        )
        runs = await self._slot_runs(
            tenant_id, [slot for listed in slots.values() for slot in listed]
        )
        enabled = (await self._settings(tenant_id)).enabled
        return [
            schedule_view(
                schedule, slots=slots.get(schedule.schedule_id, []), runs=runs, enabled=enabled
            )
            for schedule in schedules
        ]

    async def _slot_runs(
        self, tenant_id: str, slots: Sequence[ScheduleSlot]
    ) -> dict[str, IngestionTask]:
        """Read the runs slots name, keeping only the tenant's own.

        One read per run: a page shows one slot per schedule and a schedule shows 20.
        """
        registry = await self._runs()
        runs: dict[str, IngestionTask] = {}
        for ingestion_id in {slot.ingestion_id for slot in slots if slot.ingestion_id}:
            task = await registry.get(ingestion_id)
            if task is not None and task.request.get("tenant_id") == tenant_id:
                runs[ingestion_id] = task
        return runs

    async def _settings(self, tenant_id: str) -> SchedulesGroup:
        """Read the tenant's ``schedules.*`` settings, or their defaults without a store."""
        return await read_schedule_settings(self._control_plane().config, tenant_id)

    def _schedules(self) -> ScheduleRepositoryPort:
        repository = self._control_plane().schedules
        if repository is None:
            raise HarborUnavailableError("this deployment has no schedule store")
        return repository


def _expected_version(current: Schedule | None, conditions: WriteConditions) -> int | None:
    """Turn ``If-Match`` into the version the stored schedule must have, checked early.

    The repository checks again atomically; checking here keeps a write that will be
    refused from touching the timer.

    Args:
        current: The stored schedule, or ``None`` when the ID is free.
        conditions: The preconditions the caller sent.

    Returns:
        The version the write must find, or ``None`` when the caller asked for none.

    Raises:
        ScheduleIdTakenError: ``create_only`` and the schedule exists.
        HarborPreconditionFailedError: ``If-Match`` does not hold.
    """
    if conditions.create_only and current is not None:
        raise ScheduleIdTakenError(f"schedule {current.schedule_id!r} already exists")
    expected = conditions.expected_version
    if expected == ANY_VERSION:
        if current is None:
            raise HarborPreconditionFailedError("If-Match: * needs an existing schedule")
        return current.version
    if expected is not None and (current is None or current.version != expected):
        raise HarborPreconditionFailedError("the schedule's version does not match If-Match")
    return expected


def _took_over_the_id(schedule: Schedule, due_at: datetime) -> bool:
    """Whether the slot due at ``due_at`` is one of a deleted schedule with the same ID."""
    return due_at < schedule.created_at


def _fired_too_late(schedule: Schedule, due_at: datetime, fired_at: datetime | None) -> bool:
    """Whether a slot fired later than its catch-up window plus its jitter."""
    if fired_at is None:
        return False
    window = catch_up_window_seconds(
        catch_up=schedule.catch_up, period_seconds=_period_seconds(schedule)
    )
    return fired_at - due_at > timedelta(seconds=window + schedule.jitter_seconds)


def _period_seconds(schedule: Schedule) -> int:
    """The interval, or the shortest gap between the cron expression's runs."""
    if schedule.interval_seconds is not None:
        return schedule.interval_seconds
    return min_cron_gap_seconds(schedule.cron or "")


def _blocking_run(error: HarborAlreadyRunningError) -> str | None:
    """The run that made a slot skip or wait, from the conflict's details."""
    ingestion_id = error.details.get("ingestion_id")
    return str(ingestion_id) if ingestion_id else None


def _reached_failure_limit(schedule: Schedule, failures: int) -> bool:
    return 0 < schedule.pause_after_failures <= failures


def _error_category(task: IngestionTask) -> str:
    summary = task.summary
    category = summary.get("error_code") if isinstance(summary, dict) else None
    return str(category) if category else "unknown"


def _recorded_start(slots: Sequence[ScheduleSlot], due_at: datetime) -> SlotStart | None:
    """Return what the slot due at ``due_at`` is already recorded as, once it stopped waiting."""
    for slot in slots:
        if slot.due_at == due_at and not slot.manual and slot.outcome != "queued":
            return SlotStart(slot.outcome, slot.ingestion_id)
    return None
