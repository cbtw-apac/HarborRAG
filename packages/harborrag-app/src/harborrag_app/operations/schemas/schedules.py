"""Request and response schemas of the ``/v1/admin/schedules`` operations.

Imports no web framework. Shape checks live here; timetable rules that depend on
the tenant's settings are checked by the schedule service.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from harborrag_app.operations.schemas.common import (
    ApiModel,
    RouteQuery,
    StorableConnectionRef,
    StorableId,
)
from harborrag_app.operations.schemas.connections import ID_PATTERN

ScheduleOperationName = Literal["start_ingestion"]
ScheduleStateName = Literal["active", "paused"]


class ScheduleCreateRequest(ApiModel):
    """The body of ``POST /v1/admin/schedules``: the one schedule of a source.

    The schedule's ``schedule_id`` is set by the server, derived from the source.
    """

    project_id: StorableId = Field(description="Project the source belongs to")
    source_id: StorableId = Field(
        description="The connection_id, in project_id, whose ingestion each slot starts"
    )
    cron: str = Field(
        min_length=1,
        max_length=200,
        description="Five-field cron expression; no gap between runs may be under "
        "schedules.min_interval",
    )
    timezone: str = Field(min_length=1, description="IANA time zone the cron expression runs in")
    mode: Literal["incremental", "force"] = Field(
        "incremental", description="Ingestion mode each slot asks for"
    )
    overlap_policy: Literal["skip", "queue"] = Field(
        "skip",
        description="When the source already has a run: skip drops the slot, queue starts "
        "it when that run ends (one slot waits at most)",
    )
    description: str | None = Field(None, max_length=200)

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "examples": [
                {
                    "project_id": "demo",
                    "source_id": "demo-tickets",
                    "cron": "0 * * * *",
                    "timezone": "Asia/Ho_Chi_Minh",
                    "mode": "incremental",
                    "overlap_policy": "skip",
                    "description": "DEMO tickets every hour",
                }
            ]
        },
    )


class SchedulePatchRequest(ApiModel):
    """The fields of ``PATCH /v1/admin/schedules/{schedule_id}`` to change; omit the rest."""

    cron: str | None = Field(
        None, min_length=1, max_length=200, description="Replaces the schedule's timetable"
    )
    timezone: str | None = Field(None, min_length=1)
    mode: Literal["incremental", "force"] | None = None
    overlap_policy: Literal["skip", "queue"] | None = None

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={"examples": [{"cron": "0 2 * * 0", "timezone": "Asia/Ho_Chi_Minh"}]},
    )

    @model_validator(mode="after")
    def _something_to_change(self) -> SchedulePatchRequest:
        """Refuse an empty PATCH, which would change nothing."""
        changed = (self.cron, self.timezone, self.mode, self.overlap_policy)
        if all(value is None for value in changed):
            raise ValueError("set at least one of cron, timezone, mode and overlap_policy")
        return self


class SchedulePauseRequest(ApiModel):
    """Optional body of the schedule actions; only ``pause`` reads it."""

    reason: str | None = Field(
        None, max_length=200, description="pause only; shown in paused.reason"
    )


class ScheduleListQuery(RouteQuery):
    """Filters and paging for listing schedules."""

    project_id: StorableId | None = None
    connection_ref: StorableConnectionRef | None = Field(
        None, description="Connection ref: project_id/connection_id"
    )
    operation: ScheduleOperationName | None = Field(
        None, description="The operation each slot calls"
    )
    state: ScheduleStateName | None = None
    due_before: AwareDatetime | None = Field(
        None, description="Only schedules whose next_run_at is earlier"
    )
    source_id: StorableId | None = Field(
        None, description="Only schedules of this source; with project_id, one project's source"
    )
    enabled: bool | None = Field(
        None, description="true for schedules that run, false for paused ones"
    )
    cursor: str | None = Field(None, description="next_cursor from the previous page")
    limit: int = Field(default=20, ge=1, le=100, description="Page size")


class ScheduleInputOut(BaseModel):
    """The input each slot sends to its operation."""

    project_id: str
    connection_id: str
    mode: Literal["incremental", "force"]


class SchedulePausedOut(BaseModel):
    """Why, by whom and when a schedule was paused."""

    reason: str
    by: str = Field(description="Who paused it, or system for an automatic pause")
    at: datetime


class SlotRunOut(BaseModel):
    """The run a slot started, or the one that made it skip or wait."""

    type: Literal["ingestion"]
    id: str
    status: str


class ScheduleSlotOut(BaseModel):
    """One time a schedule came due, and what it did."""

    due_at: datetime
    outcome: Literal["started", "skipped", "queued"]
    reason: (
        Literal[
            "already_running",
            "disabled_by_setting",
            "connection_deleting",
            "reference_not_found",
            "start_failed",
        ]
        | None
    ) = Field(
        description="Why the slot was skipped or queued; null when it started, or when the "
        "run's own checks refused it"
    )
    manual: bool = Field(description="true when POST …/trigger started it")
    run: SlotRunOut | None


class ScheduleOut(BaseModel):
    """One schedule: which operation it calls with which input, and on what timetable."""

    schedule_id: str = Field(
        pattern=ID_PATTERN,
        description="Derived from the source by POST; unique in the tenant",
    )
    description: str | None
    operation: ScheduleOperationName
    input: ScheduleInputOut
    source_id: str = Field(description="The connection each slot runs ingestion for")
    connection_ref: str = Field(description="project_id/connection_id from input")
    enabled: bool = Field(description="false while the schedule is paused")
    mode: Literal["incremental", "force"] = Field(description="Ingestion mode each slot asks for")
    overlap_policy: Literal["skip", "queue"] = Field(
        description="skip drops a slot while the source has a run; queue waits for that run"
    )
    interval: str | None = Field(description="ISO 8601 duration; null when cron is set")
    cron: str | None = Field(description="Five-field cron expression; null when interval is set")
    timezone: str = Field(description="IANA time zone the cron expression runs in")
    jitter: str
    if_running: Literal["skip", "queue"]
    catch_up: bool
    pause_after_failures: int
    state: ScheduleStateName
    paused: SchedulePausedOut | None
    next_run_at: datetime | None = Field(
        description="null while paused or while schedules.enabled is false"
    )
    last_run_at: datetime | None = Field(
        description="When a slot last started a run; null before the first"
    )
    last_success_at: datetime | None = Field(
        description="When a run of this schedule last succeeded; null before the first"
    )
    consecutive_failures: int
    recent_slots: list[ScheduleSlotOut] = Field(
        description="Newest first: the last 20 slots, including skipped ones. Lists carry "
        "only the latest"
    )
    created_by: str = Field(description="Read from the token")
    updated_by: str = Field(description="Read from the token")
    created_at: datetime
    updated_at: datetime


class SchedulePage(BaseModel):
    """One page of schedules, newest first."""

    items: list[ScheduleOut]
    next_cursor: str | None = Field(
        description="Pass as cursor to get the next page; null on the last page"
    )
