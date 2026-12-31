"""A slot whose start failed is recorded later, with the run it had registered if there is one."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from harborrag_core.contracts.errors import HarborAlreadyRunningError, HarborUnavailableError
from harborrag_core.domain.schedule import ScheduleSlot
from harborrag_core.ingestion import IngestionTaskState
from harborrag_runtime.application.control_plane.schedule_models import SlotStart

from .schedule_doubles import TENANT
from .test_connection_schedules import DUE, KEY, WRITE, _create_again, _put, _World, _world

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NEXT_DUE = DUE + timedelta(hours=1)
AFTER_NEXT_DUE = DUE + timedelta(hours=2)


async def _queueing_world(*, busy_starts: int) -> _World:
    """A schedule that queues, whose connection refuses the next ``busy_starts`` starts."""
    world = _world()
    await _put(world, replace(WRITE, if_running="queue"))
    busy = HarborAlreadyRunningError("busy", details={"ingestion_id": "ing_busy"})
    world.starter.errors.extend([busy] * busy_starts)
    return world


async def _killed_before_the_slot_is_recorded(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the due slot in a process that dies once it holds the waiting place."""

    async def killed(**_: Any) -> None:
        raise HarborUnavailableError("the process is gone")

    async def never_ran(**_: Any) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(world.schedules, "record_slot", killed)
        patch.setattr(world.schedules, "release_queue", never_ran)
        with pytest.raises(HarborUnavailableError):
            await world.service.run_slot(KEY, due_at=DUE)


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

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)

    assert settled == SlotStart("started", "ing_registered")
    (slot,) = world.schedules.slots[(TENANT, "nightly")]
    assert (slot.outcome, slot.reason, slot.ingestion_id) == ("started", None, "ing_registered")
    assert world.schedules.rows[(TENANT, "nightly")].last_run_at == DUE + timedelta(seconds=2)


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

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)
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

    first = await world.service.settle_failed_slot(KEY, due_at=DUE)
    second = await world.service.settle_failed_slot(KEY, due_at=DUE)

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

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)

    assert settled == SlotStart("skipped")


async def test_settling_never_takes_a_manual_run_for_the_slot() -> None:
    """Kills the mutant that matches a ``trigger`` of the same moment, hiding the lost slot."""
    world = _world()
    await _put(world)
    manual = ScheduleSlot(due_at=DUE, outcome="started", ingestion_id="ing_manual", manual=True)
    await world.schedules.record_slot(tenant_id=TENANT, schedule_id="nightly", slot=manual)

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)

    assert settled == SlotStart("skipped")


async def test_settling_a_slot_that_had_waited_records_it_and_frees_its_place() -> None:
    """Kills the mutants: the ``queued`` record taken for the outcome, and the place kept."""
    world = _world()
    await _put(world, replace(WRITE, if_running="queue"))
    world.starter.errors.append(
        HarborAlreadyRunningError("busy", details={"ingestion_id": "ing_busy"})
    )
    await world.service.run_slot(KEY, due_at=DUE)

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)

    assert settled == SlotStart("skipped")
    assert [slot.reason for slot in world.schedules.slots[(TENANT, "nightly")]] == [
        "start_failed",
        "already_running",
    ]
    assert world.schedules.waiting == {}


@pytest.mark.parametrize("recorded", [False, True], ids=["before-record", "after-record"])
async def test_settling_a_due_slot_lost_while_queueing_frees_its_place(
    recorded: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slot lost after it took the waiting place has no workflow left that waits.

    Kills the mutant that frees the place only after a wait: every later slot is then
    skipped as ``already_running`` for 25 hours.
    """
    world = await _queueing_world(busy_starts=2)
    if recorded:
        await world.service.run_slot(KEY, due_at=DUE)
    else:
        await _killed_before_the_slot_is_recorded(world, monkeypatch)

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)
    later = await world.service.run_slot(KEY, due_at=NEXT_DUE)

    assert settled == SlotStart("skipped")
    assert later == SlotStart("queued", "ing_busy")


async def test_settling_a_due_slot_leaves_the_place_of_a_slot_that_waits() -> None:
    """Kills the mutant that frees the place whoever holds it: two slots then wait at once."""
    world = await _queueing_world(busy_starts=2)
    await world.service.run_slot(KEY, due_at=DUE)

    await world.service.settle_failed_slot(KEY, due_at=NEXT_DUE)
    later = await world.service.run_slot(KEY, due_at=AFTER_NEXT_DUE)

    assert later == SlotStart("skipped", "ing_busy")


async def test_settling_again_leaves_the_place_a_later_slot_took() -> None:
    """A settle whose answer was lost is retried after the next slot started to wait."""
    world = await _queueing_world(busy_starts=3)
    await world.service.run_slot(KEY, due_at=DUE)
    await world.service.settle_failed_slot(KEY, due_at=DUE)
    await world.service.run_slot(KEY, due_at=NEXT_DUE)

    await world.service.settle_failed_slot(KEY, due_at=DUE)
    later = await world.service.run_slot(KEY, due_at=AFTER_NEXT_DUE)

    assert later == SlotStart("skipped", "ing_busy")


async def test_a_slot_already_settled_cannot_take_the_place_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start that timed out may still be running when its slot is settled.

    Kills the mutant that lets it take the place anyway, after the settle looked for it.
    """
    world = await _queueing_world(busy_starts=2)
    claim = world.schedules.claim_queue

    async def claim_after_the_settle(**slot: Any) -> bool:
        monkeypatch.setattr(world.schedules, "claim_queue", claim)
        await world.service.settle_failed_slot(KEY, due_at=DUE)
        return await claim(**slot)

    monkeypatch.setattr(world.schedules, "claim_queue", claim_after_the_settle)

    late = await world.service.run_slot(KEY, due_at=DUE)
    later = await world.service.run_slot(KEY, due_at=NEXT_DUE)

    assert late == SlotStart("skipped", "ing_busy")
    assert later == SlotStart("queued", "ing_busy")


async def test_settling_a_slot_of_a_deleted_schedule_does_nothing() -> None:
    world = _world()

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)

    assert settled == SlotStart("ignored")


async def test_settling_a_slot_from_before_the_schedule_records_nothing() -> None:
    """A slot of a deleted schedule is settled after another schedule took the ID.

    Kills the mutants: the slot added to that schedule's history; the waiting place kept,
    which makes every later slot skip when two clocks differ and the slot was its own.
    """
    world = _world()
    await _put(world)
    await _create_again(world, at=DUE + timedelta(seconds=1))
    world.schedules.waiting[(TENANT, "nightly")] = DUE

    settled = await world.service.settle_failed_slot(KEY, due_at=DUE)

    assert settled == SlotStart("ignored")
    assert world.schedules.slots == {}
    assert world.schedules.waiting == {}
