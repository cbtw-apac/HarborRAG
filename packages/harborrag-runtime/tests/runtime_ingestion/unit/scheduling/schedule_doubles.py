"""In-memory stand-ins for the schedule use cases' repository, timers, starter and runs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from harborrag_core.config_store.levels import SettingsLevel
from harborrag_core.config_store.resolution import EffectiveSettings, EffectiveValue
from harborrag_core.contracts.errors import (
    HarborPreconditionFailedError,
    HarborUnavailableError,
    ScheduleIdTakenError,
)
from harborrag_core.domain.schedule import (
    RECENT_SLOT_LIMIT,
    Schedule,
    ScheduleFilter,
    SchedulePause,
    ScheduleSlot,
)
from harborrag_core.ingestion import IngestionTask, IngestionTaskState
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey

TENANT = "acme"
NEXT_RUN = datetime(2026, 11, 28, 2, 0, tzinfo=UTC)


class FakeSchedules:
    """``ScheduleRepositoryPort`` in memory, following the port's version rules."""

    def __init__(self) -> None:
        """Initialize isolated schedules, slot histories and waiting places."""
        self.rows: dict[tuple[str, str], Schedule] = {}
        self.slots: dict[tuple[str, str], list[ScheduleSlot]] = {}
        self.waiting: set[tuple[str, str]] = set()

    async def get(self, *, tenant_id: str, schedule_id: str) -> Schedule | None:
        """Look up a schedule within its tenant."""
        return self.rows.get((tenant_id, schedule_id))

    async def page(
        self, *, tenant_id: str, filters: ScheduleFilter, limit: int, cursor: str | None
    ) -> tuple[list[Schedule], str | None]:
        """Return the newest rows in this tenant up to the requested limit."""
        rows = [row for (tenant, _), row in self.rows.items() if tenant == tenant_id]
        return sorted(rows, key=lambda row: row.created_at, reverse=True)[:limit], None

    async def list_for_connection(
        self, *, tenant_id: str, project_id: str, connection_id: str
    ) -> list[Schedule]:
        """Match both parts of the connection reference inside its tenant."""
        return [
            row
            for row in self.rows.values()
            if (row.tenant_id, row.project_id, row.connection_id)
            == (tenant_id, project_id, connection_id)
        ]

    async def reconciliation_page(
        self, *, after: tuple[str, str] | None, limit: int
    ) -> list[tuple[str, str]]:
        """Advance strictly past the last composite key."""
        return [key for key in sorted(self.rows) if after is None or key > after][:limit]

    async def next_runs(
        self, *, tenant_id: str, connections: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], datetime]:
        """Select the earliest active firing per requested connection."""
        wanted = set(connections)
        earliest: dict[tuple[str, str], datetime] = {}
        for row in self.rows.values():
            key = (row.project_id, row.connection_id)
            if row.tenant_id != tenant_id or key not in wanted or row.paused is not None:
                continue
            if row.next_run_at is not None and (
                key not in earliest or row.next_run_at < earliest[key]
            ):
                earliest[key] = row.next_run_at
        return earliest

    async def put(
        self, schedule: Schedule, *, expected_version: int | None, create_only: bool
    ) -> tuple[Schedule, bool]:
        """Apply write preconditions and preserve runtime state across edits."""
        key = (schedule.tenant_id, schedule.schedule_id)
        current = self.rows.get(key)
        if current is not None and create_only:
            raise ScheduleIdTakenError("taken")
        if expected_version is not None and (
            current is None or current.version != expected_version
        ):
            raise HarborPreconditionFailedError("version mismatch")
        if current is None:
            self.rows[key] = schedule
            return schedule, True
        stored = replace(
            schedule,
            paused=current.paused,
            consecutive_failures=current.consecutive_failures,
            next_run_at=current.next_run_at,
            last_run_at=current.last_run_at,
            last_success_at=current.last_success_at,
            version=current.version + 1,
            created_by=current.created_by,
            created_at=current.created_at,
        )
        self.rows[key] = stored
        return stored, False

    async def set_paused(
        self, *, tenant_id: str, schedule_id: str, paused: SchedulePause | None, actor: str
    ) -> Schedule | None:
        """Advance the version only on a pause state change."""
        current = self.rows.get((tenant_id, schedule_id))
        if current is None or (current.paused is None) == (paused is None):
            return current
        stored = replace(
            current,
            paused=paused,
            version=current.version + 1,
            updated_by=actor,
            consecutive_failures=current.consecutive_failures if paused else 0,
            next_run_at=None if paused else current.next_run_at,
        )
        self.rows[(tenant_id, schedule_id)] = stored
        return stored

    async def set_next_run_at(
        self, *, tenant_id: str, schedule_id: str, next_run_at: datetime | None
    ) -> None:
        """Update the cached firing time for an existing schedule."""
        current = self.rows.get((tenant_id, schedule_id))
        if current is not None:
            self.rows[(tenant_id, schedule_id)] = replace(current, next_run_at=next_run_at)

    async def record_run_outcome(
        self,
        *,
        tenant_id: str,
        schedule_id: str,
        failed: bool,
        completed_at: datetime | None = None,
        submitted_at: datetime | None = None,
    ) -> int:
        """Ignore earlier schedules' runs and keep the latest successful completion."""
        current = self.rows.get((tenant_id, schedule_id))
        if current is None or (submitted_at is not None and current.created_at > submitted_at):
            return 0
        failures = current.consecutive_failures + 1 if failed else 0
        last_success = current.last_success_at
        if (
            not failed
            and completed_at is not None
            and (last_success is None or completed_at > last_success)
        ):
            last_success = completed_at
        self.rows[(tenant_id, schedule_id)] = replace(
            current, consecutive_failures=failures, last_success_at=last_success
        )
        return failures

    async def claim_queue(self, *, tenant_id: str, schedule_id: str) -> bool:
        """Claim the schedule's single waiting place."""
        if (tenant_id, schedule_id) in self.waiting:
            return False
        self.waiting.add((tenant_id, schedule_id))
        return True

    async def release_queue(self, *, tenant_id: str, schedule_id: str) -> None:
        """Release a reservation even if already cleared."""
        self.waiting.discard((tenant_id, schedule_id))

    async def record_slot(self, *, tenant_id: str, schedule_id: str, slot: ScheduleSlot) -> None:
        """Retain bounded history and advance the last start only for started slots."""
        if (tenant_id, schedule_id) in self.rows:
            if slot.outcome == "started":
                current = self.rows[(tenant_id, schedule_id)]
                self.rows[(tenant_id, schedule_id)] = replace(
                    current,
                    last_run_at=max(current.last_run_at or current.created_at, datetime.now(UTC)),
                )
            slots = self.slots.setdefault((tenant_id, schedule_id), [])
            slots.insert(0, slot)
            del slots[RECENT_SLOT_LIMIT:]

    async def recent_slots(
        self, *, tenant_id: str, schedule_ids: Sequence[str], limit: int
    ) -> dict[str, list[ScheduleSlot]]:
        """Return newest slots first for the selected schedules."""
        return {
            schedule_id: self.slots[(tenant_id, schedule_id)][:limit]
            for schedule_id in schedule_ids
            if (tenant_id, schedule_id) in self.slots
        }

    async def delete(self, *, tenant_id: str, schedule_id: str) -> bool:
        """Remove the row and its recorded slots."""
        self.slots.pop((tenant_id, schedule_id), None)
        return self.rows.pop((tenant_id, schedule_id), None) is not None


@dataclass
class FakeTimers:
    """Timer engine double that records every call and can be unreachable."""

    unreachable: bool = False
    calls: list[tuple[Any, ...]] = field(default_factory=list)

    async def put(self, schedule: Schedule, *, catch_up_window_seconds: int) -> datetime | None:
        """Capture the requested policy and return a time only for active schedules."""
        self._check()
        self.calls.append(("put", schedule.schedule_id, catch_up_window_seconds, schedule.paused))
        return None if schedule.paused is not None else NEXT_RUN

    async def pause(self, tenant_id: str, schedule_id: str, *, note: str) -> None:
        """Record the pause note sent to the timer."""
        self._check()
        self.calls.append(("pause", schedule_id, note))

    async def next_run_at(self, tenant_id: str, schedule_id: str) -> datetime | None:
        """Return the scripted next firing while the engine is reachable."""
        self.calls.append(("next_run_at", schedule_id))
        return NEXT_RUN

    async def delete(self, tenant_id: str, schedule_id: str) -> None:
        """Record a timer removal."""
        self._check()
        self.calls.append(("delete", schedule_id))

    async def follow(self, tenant_id: str, schedule_id: str, ingestion_id: str) -> None:
        """Capture the ingestion selected for manual follow-up."""
        self._check()
        self.calls.append(("follow", schedule_id, ingestion_id))

    def _check(self) -> None:
        if self.unreachable:
            raise HarborUnavailableError("timer engine down")


@dataclass
class FakeStarter:
    """``IngestionStarter`` stand-in: queued runs ``ing_1``, ``ing_2``, ... or scripted errors."""

    errors: list[Exception] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def start(self, key: ConnectionKey, **options: Any) -> dict[str, Any]:
        """Record submission options and return a run ID or the next scripted failure."""
        self.calls.append({"key": key, **options})
        if self.errors:
            raise self.errors.pop(0)
        return {"ingestion_id": f"ing_{len(self.calls)}", "status": "queued"}


@dataclass
class FakeRuns:
    """Run registry stand-in holding tasks by ID."""

    tasks: dict[str, IngestionTask] = field(default_factory=dict)

    async def get(self, task_id: str) -> IngestionTask | None:
        """Look up the recorded ingestion state by task ID."""
        return self.tasks.get(task_id)

    async def latest_for_connection(
        self, *, tenant_id: str, connection_id: str
    ) -> IngestionTask | None:
        """Return the newest run added for the connection."""
        found = [
            task
            for task in self.tasks.values()
            if (task.request.get("tenant_id"), task.request.get("connection_id"))
            == (tenant_id, connection_id)
        ]
        return found[-1] if found else None

    def add(
        self,
        task_id: str,
        status: IngestionTaskState,
        *,
        tenant_id: str = TENANT,
        submitted_at: datetime | None = None,
        **request: str,
    ) -> None:
        """Seed a task with its submission time and tenant."""
        self.tasks[task_id] = IngestionTask(
            task_id=task_id,
            source_scope_id="scope-1",
            status=status,
            submitted_at=submitted_at or datetime.now(UTC),
            request={"tenant_id": tenant_id, **request},
            summary={"error_code": "connector_auth"},
        )


@dataclass
class FakeConfig:
    """``ConfigProvider`` stand-in answering the ``schedules.*`` settings."""

    values: dict[str, object]

    async def effective(self, tenant_id: str, level: SettingsLevel) -> EffectiveSettings:
        """Resolve schedule settings for the requested configuration level."""
        return EffectiveSettings(
            revision=1,
            values={
                f"schedules.{name}": EffectiveValue(value, "tenant")
                for name, value in self.values.items()
            },
        )
