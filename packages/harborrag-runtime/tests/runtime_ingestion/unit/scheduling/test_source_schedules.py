"""One schedule per source: create and PATCH on ConnectionScheduleService, over in-memory stores."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborPreconditionFailedError,
    HarborUnavailableError,
    HarborValidationError,
    SourceNotFoundError,
    SourceScheduleExistsError,
)
from harborrag_core.domain.schedule import Schedule
from harborrag_core.ingestion import IngestionTaskState
from harborrag_engine.control_plane.connection_views import ANY_VERSION
from harborrag_runtime.application.control_plane.schedule_models import (
    ScheduleKey,
    ScheduleWrite,
    SourceSchedulePatch,
    source_schedule_id,
)

from .schedule_doubles import NEXT_RUN, TENANT
from .test_connection_schedules import DUE, KEY, WRITE, _put, _World, _world

pytestmark = pytest.mark.asyncio

SOURCE = ScheduleWrite(
    project_id="demo", connection_id="demo-tickets", cron="0 * * * *", timezone="UTC"
)
SOURCE_KEY = ScheduleKey(TENANT, source_schedule_id("demo", "demo-tickets"))


def _stored(world: _World, key: ScheduleKey) -> Schedule:
    """The schedule the store holds under ``key``; the double keeps rows by key."""
    row = world.schedules.rows.get((key.tenant_id, key.schedule_id))
    assert row is not None
    return row


async def test_create_stores_the_source_schedule_under_its_derived_id() -> None:
    world = _world()

    view, version = await world.service.create(TENANT, SOURCE, actor="u_ops")

    assert (version, view["schedule_id"]) == (1, SOURCE_KEY.schedule_id)
    assert view["schedule_id"].startswith("src_")
    assert (view["enabled"], view["mode"], view["overlap_policy"]) == (True, "incremental", "skip")
    assert view["next_run_at"] == NEXT_RUN
    assert view["last_run_at"] is None and view["last_success_at"] is None
    assert world.timers.calls[-1][1] == SOURCE_KEY.schedule_id


async def test_create_takes_queue_and_force_as_given() -> None:
    world = _world()
    write = ScheduleWrite(
        project_id="demo",
        connection_id="demo-tickets",
        cron="0 * * * *",
        mode="force",
        if_running="queue",
    )

    view, _ = await world.service.create(TENANT, write, actor="u_ops")

    assert (view["mode"], view["overlap_policy"]) == ("force", "queue")


async def test_a_second_create_for_a_source_is_refused_and_the_first_is_unchanged() -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")
    before = _stored(world, SOURCE_KEY)

    with pytest.raises(SourceScheduleExistsError):
        await world.service.create(TENANT, replace(SOURCE, cron="0 6 * * *"), actor="u_ops")

    assert _stored(world, SOURCE_KEY) == before


async def test_a_schedule_made_under_another_id_blocks_a_create_for_its_source() -> None:
    world = _world()
    await _put(
        world, ScheduleWrite(project_id="demo", connection_id="demo-tickets", interval="PT1H")
    )

    with pytest.raises(SourceScheduleExistsError) as refused:
        await world.service.create(TENANT, SOURCE, actor="u_ops")

    assert refused.value.details == {"schedule_id": KEY.schedule_id}
    assert list(world.schedules.rows) == [(TENANT, KEY.schedule_id)]


async def test_a_create_that_loses_a_race_for_the_derived_id_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")

    async def no_listing(**_: object) -> list[Schedule]:
        return []

    # The listing saw nothing, as it would for a create that raced the first one.
    monkeypatch.setattr(world.schedules, "list_for_connection", no_listing)

    with pytest.raises(SourceScheduleExistsError):
        await world.service.create(TENANT, SOURCE, actor="u_ops")

    assert _stored(world, SOURCE_KEY).version == 1


@pytest.mark.parametrize(
    ("project_id", "connection_id"),
    [("demo", "nope"), ("nope", "demo-tickets")],
    ids=["unknown-connection", "unknown-project"],
)
async def test_a_create_for_an_unknown_source_is_not_found(
    project_id: str, connection_id: str
) -> None:
    world = _world()
    write = ScheduleWrite(project_id=project_id, connection_id=connection_id, cron="0 * * * *")

    with pytest.raises(SourceNotFoundError):
        await world.service.create(TENANT, write, actor="u_ops")

    assert world.schedules.rows == {}


async def test_a_create_with_a_broken_cron_stores_nothing() -> None:
    world = _world()
    write = ScheduleWrite(project_id="demo", connection_id="demo-tickets", cron="61 * * * *")

    with pytest.raises(HarborValidationError) as refused:
        await world.service.create(TENANT, write, actor="u_ops")

    errors: list[dict[str, str]] = refused.value.details["errors"]  # type: ignore[assignment]
    assert {item["field"] for item in errors} == {"cron"}
    assert world.schedules.rows == {}


async def test_a_create_stores_nothing_while_the_timer_is_unreachable() -> None:
    world = _world()
    world.timers.unreachable = True

    with pytest.raises(HarborUnavailableError):
        await world.service.create(TENANT, SOURCE, actor="u_ops")

    assert world.schedules.rows == {}


async def test_patch_replaces_the_cron_and_recalculates_the_next_run() -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")

    view, version = await world.service.patch(
        SOURCE_KEY, SourceSchedulePatch(cron="0 2 * * *"), actor="u_ops", expected_version=1
    )

    assert (view["cron"], view["interval"], version) == ("0 2 * * *", None, 2)
    assert view["next_run_at"] == NEXT_RUN
    assert world.timers.calls[-1][1] == SOURCE_KEY.schedule_id


async def test_patch_keeps_the_pause_the_failures_and_the_fields_it_does_not_name() -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")
    await world.service.pause(SOURCE_KEY, reason="Jira maintenance", actor="u_ops")

    view, _ = await world.service.patch(
        SOURCE_KEY,
        SourceSchedulePatch(timezone="Asia/Ho_Chi_Minh", if_running="queue"),
        actor="u_ops",
        expected_version=None,
    )

    assert (view["enabled"], view["next_run_at"]) == (False, None)
    assert (view["timezone"], view["overlap_policy"], view["cron"]) == (
        "Asia/Ho_Chi_Minh",
        "queue",
        "0 * * * *",
    )
    assert view["paused"]["reason"] == "Jira maintenance"


async def test_patch_changes_mode_and_overlap_policy() -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")

    view, _ = await world.service.patch(
        SOURCE_KEY,
        SourceSchedulePatch(mode="force", if_running="queue"),
        actor="u_ops",
        expected_version=None,
    )

    assert (view["mode"], view["overlap_policy"], view["input"]["mode"]) == (
        "force",
        "queue",
        "force",
    )


async def test_patch_with_a_stale_version_changes_nothing() -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")
    before = _stored(world, SOURCE_KEY)

    with pytest.raises(HarborPreconditionFailedError):
        await world.service.patch(
            SOURCE_KEY,
            SourceSchedulePatch(cron="0 2 * * *"),
            actor="u_ops",
            expected_version=7,
        )

    assert _stored(world, SOURCE_KEY) == before


@pytest.mark.parametrize("expected_version", [None, ANY_VERSION])
async def test_patch_refuses_a_concurrent_change(
    monkeypatch: pytest.MonkeyPatch,
    expected_version: int | None,
) -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")
    original_get = world.schedules.get
    reads = 0

    async def racing_get(*, tenant_id: str, schedule_id: str) -> Schedule | None:
        nonlocal reads
        reads += 1
        if reads == 2:
            row = _stored(world, SOURCE_KEY)
            world.schedules.rows[(tenant_id, schedule_id)] = replace(
                row, version=row.version + 1, mode="force"
            )
        return await original_get(tenant_id=tenant_id, schedule_id=schedule_id)

    monkeypatch.setattr(world.schedules, "get", racing_get)

    with pytest.raises(HarborPreconditionFailedError):
        await world.service.patch(
            SOURCE_KEY,
            SourceSchedulePatch(cron="0 2 * * *"),
            actor="u_ops",
            expected_version=expected_version,
        )

    assert _stored(world, SOURCE_KEY).mode == "force"
    assert _stored(world, SOURCE_KEY).cron == SOURCE.cron


async def test_patch_refuses_a_version_newer_than_the_schedule_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kills the mutant that checks ``If-Match`` only on the second read, losing a change."""
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")
    read = _stored(world, SOURCE_KEY)
    changed = replace(read, version=read.version + 1, mode="force")
    world.schedules.rows[(TENANT, SOURCE_KEY.schedule_id)] = changed
    original_get = world.schedules.get
    stale = [read]

    async def stale_first_get(**key: str) -> Schedule | None:
        return stale.pop() if stale else await original_get(**key)

    monkeypatch.setattr(world.schedules, "get", stale_first_get)

    with pytest.raises(HarborPreconditionFailedError):
        await world.service.patch(
            SOURCE_KEY,
            SourceSchedulePatch(cron="0 2 * * *"),
            actor="u_ops",
            expected_version=changed.version,
        )

    assert _stored(world, SOURCE_KEY) == changed


async def test_patch_with_a_broken_cron_changes_nothing() -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")
    before = _stored(world, SOURCE_KEY)

    with pytest.raises(HarborValidationError):
        await world.service.patch(
            SOURCE_KEY, SourceSchedulePatch(cron="61 * * * *"), actor="u_ops", expected_version=None
        )

    assert _stored(world, SOURCE_KEY) == before


async def test_patch_to_a_more_frequent_cron_cuts_the_stored_jitter_to_its_limit() -> None:
    """PATCH has no jitter field, so a refusal would leave the caller no way to fix it."""
    world = _world()
    await _put(world, replace(WRITE, jitter="PT30M"))

    view, _ = await world.service.patch(
        KEY, SourceSchedulePatch(cron="*/20 * * * *"), actor="u_ops", expected_version=None
    )

    assert (view["cron"], view["jitter"]) == ("*/20 * * * *", "PT10M")


async def test_patch_of_a_missing_schedule_is_not_found() -> None:
    from harborrag_core.contracts.errors import ScheduleNotFoundError

    world = _world()

    with pytest.raises(ScheduleNotFoundError):
        await world.service.patch(
            SOURCE_KEY, SourceSchedulePatch(cron="0 2 * * *"), actor="u_ops", expected_version=None
        )


@pytest.mark.parametrize("manual", [False, True], ids=["slot", "trigger"])
async def test_run_times_are_when_the_run_was_submitted_and_ended(manual: bool) -> None:
    """Kills the mutants: the recording time, or the slot's due time, stored for the run's."""
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")
    submitted = _stored(world, SOURCE_KEY).created_at + timedelta(hours=1)
    completed = submitted + timedelta(minutes=10)
    world.starter.created_at = submitted

    if manual:
        run_id = str((await world.service.trigger(SOURCE_KEY))["ingestion_id"])
    else:
        run_id = str((await world.service.run_slot(SOURCE_KEY, due_at=DUE)).ingestion_id)
    world.runs.add(
        run_id, IngestionTaskState.COMPLETED, submitted_at=submitted, completed_at=completed
    )
    await world.service.finish_run(SOURCE_KEY, run_id)

    stored = _stored(world, SOURCE_KEY)
    assert (stored.last_run_at, stored.last_success_at) == (submitted, completed)


async def test_run_times_follow_a_started_and_a_succeeded_run() -> None:
    world = _world()
    await world.service.create(TENANT, SOURCE, actor="u_ops")

    started = await world.service.run_slot(SOURCE_KEY, due_at=DUE)
    assert started.outcome == "started" and started.ingestion_id is not None
    world.runs.add(started.ingestion_id, IngestionTaskState.PARTIAL)
    await world.service.finish_run(SOURCE_KEY, started.ingestion_id)
    after_success = _stored(world, SOURCE_KEY)
    assert after_success.last_run_at is not None
    assert after_success.last_success_at is not None

    failed = await world.service.run_slot(SOURCE_KEY, due_at=DUE)
    assert failed.ingestion_id is not None
    world.runs.add(failed.ingestion_id, IngestionTaskState.FAILED)
    await world.service.finish_run(SOURCE_KEY, failed.ingestion_id)
    after_failure = _stored(world, SOURCE_KEY)
    assert after_failure.last_success_at == after_success.last_success_at
    assert after_failure.last_run_at is not None
