"""A slot whose start failed is recorded later, with the run it had registered if there is one."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from harborrag_core.contracts.errors import HarborAlreadyRunningError
from harborrag_core.domain.schedule import ScheduleSlot
from harborrag_core.ingestion import IngestionTaskState
from harborrag_runtime.application.control_plane.schedule_models import SlotAttempt, SlotStart

from .schedule_doubles import TENANT
from .test_connection_schedules import DUE, KEY, WRITE, _put, _World, _world

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _add_run(world: _World, *, actor: str, actor_type: str, submitted_at: datetime) -> None:
    """Register a pending run of the schedule's connection, as a start does first."""
    world.runs.add(
        "ing_registered",
        IngestionTaskState.PENDING,
        submitted_at=submitted_at,
        connection_id="demo/demo-tickets",
        actor=actor,
        actor_type=actor_type,
    )


async def test_settling_a_failed_start_finds_the_run_it_had_registered() -> None:
    """The workflow service was down, so recovery starts the run the slot registered.

    Kills the mutant that always records a skip: the run happens, but the schedule shows
    none and its failure never counts toward ``pause_after_failures``.
    """
    world = _world()
    await _put(world)
    _add_run(world, actor="nightly", actor_type="schedule", submitted_at=DUE + timedelta(seconds=2))

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE, attempt=SlotAttempt.DUE)

    assert settled == SlotStart("started", "ing_registered")
    (slot,) = world.schedules.slots[(TENANT, "nightly")]
    assert (slot.outcome, slot.reason, slot.ingestion_id) == ("started", None, "ing_registered")


@pytest.mark.parametrize(
    ("actor", "actor_type", "submitted_at"),
    [
        ("nightly", "schedule", DUE - timedelta(minutes=1)),
        ("nightly", "user", DUE + timedelta(seconds=2)),
        ("hourly", "schedule", DUE + timedelta(seconds=2)),
    ],
    ids=["earlier-slot", "user-of-that-name", "other-schedule"],
)
async def test_settling_never_claims_a_run_the_slot_did_not_start(
    actor: str, actor_type: str, submitted_at: datetime
) -> None:
    """Kills the mutants: the starter or the time of the connection's latest run ignored.

    The slot is recorded as skipped and does not count as a failed run, because an outage
    says nothing about the connection.
    """
    world = _world()
    await _put(world)
    _add_run(world, actor=actor, actor_type=actor_type, submitted_at=submitted_at)

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE, attempt=SlotAttempt.DUE)
    view, _ = await world.service.get(KEY)

    (slot,) = world.schedules.slots[(TENANT, "nightly")]
    assert settled == SlotStart("skipped")
    assert (slot.outcome, slot.reason, slot.ingestion_id) == ("skipped", "start_failed", None)
    assert view["consecutive_failures"] == 0


async def test_settling_again_or_after_a_stored_slot_records_nothing_new() -> None:
    """The start may have stored its slot and lost only its answer; a settle may be retried.

    Kills the mutant that records without looking: one night then shows two slots.
    """
    world = _world()
    await _put(world)
    started = await world.service.run_slot(KEY, due_at=DUE)

    first = await world.service.settle_failed_slot(KEY, due_at=DUE, attempt=SlotAttempt.DUE)
    second = await world.service.settle_failed_slot(KEY, due_at=DUE, attempt=SlotAttempt.DUE)

    assert first == second == started
    assert len(world.schedules.slots[(TENANT, "nightly")]) == 1


async def test_settling_never_takes_the_run_of_a_later_slot() -> None:
    """After a long outage the next slot may have started its run before this one settles.

    Kills the mutant that counts that run for both: one failure would then count twice
    toward ``pause_after_failures``.
    """
    world = _world()
    await _put(world)
    later = DUE + timedelta(hours=1)
    _add_run(world, actor="nightly", actor_type="schedule", submitted_at=later)
    started = ScheduleSlot(due_at=later, outcome="started", ingestion_id="ing_registered")
    await world.schedules.record_slot(tenant_id=TENANT, schedule_id="nightly", slot=started)

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE, attempt=SlotAttempt.DUE)

    assert settled == SlotStart("skipped")


async def test_settling_never_takes_a_manual_run_for_the_slot() -> None:
    """Kills the mutant that matches a ``trigger`` of the same moment, hiding the lost slot."""
    world = _world()
    await _put(world)
    manual = ScheduleSlot(due_at=DUE, outcome="started", ingestion_id="ing_manual", manual=True)
    await world.schedules.record_slot(tenant_id=TENANT, schedule_id="nightly", slot=manual)

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE, attempt=SlotAttempt.DUE)

    assert settled == SlotStart("skipped")


async def test_settling_a_slot_that_had_waited_records_it_and_frees_its_place() -> None:
    """Kills the mutants: the ``queued`` record taken for the outcome, and the place kept."""
    world = _world()
    await _put(world, replace(WRITE, if_running="queue"))
    world.starter.errors.append(
        HarborAlreadyRunningError("busy", details={"ingestion_id": "ing_busy"})
    )
    await world.service.run_slot(KEY, due_at=DUE)

    settled = await world.service.settle_failed_slot(
        KEY, due_at=DUE, attempt=SlotAttempt.AFTER_WAIT
    )

    assert settled == SlotStart("skipped")
    assert [slot.reason for slot in world.schedules.slots[(TENANT, "nightly")]] == [
        "start_failed",
        "already_running",
    ]
    assert world.schedules.waiting == set()


async def test_settling_a_slot_of_a_deleted_schedule_does_nothing() -> None:
    world = _world()

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE, attempt=SlotAttempt.DUE)

    assert settled == SlotStart("ignored")
