"""A finished run counts once toward its schedule's auto-pause, however often it is reported."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.ingestion import IngestionTaskState

from .test_connection_schedules import KEY, WRITE, _database_down, _put, _world

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_finish_run_pauses_as_system_after_the_failure_limit() -> None:
    world = _world()
    await _put(world, replace(WRITE, pause_after_failures=2))
    world.runs.add("ing_1", IngestionTaskState.FAILED)
    world.runs.add("ing_2", IngestionTaskState.FAILED)

    await world.service.finish_run(KEY, "ing_1")
    view, _ = await world.service.get(KEY)
    await world.service.finish_run(KEY, "ing_2")
    paused, _ = await world.service.get(KEY)

    assert view["consecutive_failures"] == 1 and view["state"] == "active"
    assert paused["state"] == "paused" and paused["paused"]["by"] == "system"
    reason = "Paused after 2 failed runs in a row (connector_auth)"
    assert paused["paused"]["reason"] == reason
    assert world.timers.calls[-1] == ("pause", "nightly", reason)


async def test_finish_run_resets_on_success_and_ignores_cancelled_and_foreign_runs() -> None:
    world = _world()
    await _put(world)
    world.runs.add("ing_failed", IngestionTaskState.FAILED)
    world.runs.add("ing_cancelled", IngestionTaskState.CANCELLED)
    world.runs.add("ing_foreign", IngestionTaskState.FAILED, tenant_id="other")
    world.runs.add("ing_ok", IngestionTaskState.PARTIAL)

    await world.service.finish_run(KEY, "ing_failed")
    await world.service.finish_run(KEY, "ing_cancelled")
    await world.service.finish_run(KEY, "ing_foreign")
    await world.service.finish_run(KEY, "ing_missing")
    counted, _ = await world.service.get(KEY)
    await world.service.finish_run(KEY, "ing_ok")
    reset, _ = await world.service.get(KEY)

    assert counted["consecutive_failures"] == 1
    assert reset["consecutive_failures"] == 0


async def test_finish_run_counts_a_run_once_however_often_it_is_repeated() -> None:
    """The activity that counts a run is retried, also after another run was counted.

    Kills the mutants: a count per call, so one failed run pauses a schedule that allows
    three; and a memory of the last run only, which counts ``ing_1`` again after ``ing_2``.
    """
    world = _world()
    await _put(world)
    world.runs.add("ing_1", IngestionTaskState.FAILED)
    world.runs.add("ing_2", IngestionTaskState.FAILED)

    for ingestion_id in ("ing_1", "ing_1", "ing_1"):
        await world.service.finish_run(KEY, ingestion_id)
    once, _ = await world.service.get(KEY)
    for ingestion_id in ("ing_2", "ing_1"):
        await world.service.finish_run(KEY, ingestion_id)
    twice, _ = await world.service.get(KEY)

    assert (once["consecutive_failures"], once["state"]) == (1, "active")
    assert (twice["consecutive_failures"], twice["state"]) == (2, "active")


async def test_finish_run_repeated_for_a_success_keeps_a_later_failure() -> None:
    """Kills the mutant that remembers failed runs only, so a repeat resets the count."""
    world = _world()
    await _put(world)
    world.runs.add("ing_ok", IngestionTaskState.COMPLETED)
    world.runs.add("ing_failed", IngestionTaskState.FAILED)

    for ingestion_id in ("ing_ok", "ing_failed", "ing_ok"):
        await world.service.finish_run(KEY, ingestion_id)
    view, _ = await world.service.get(KEY)

    assert view["consecutive_failures"] == 1


async def test_finish_run_repeated_after_a_resume_does_not_count_the_run_again() -> None:
    """Kills the mutant that forgets the counted runs when the schedule is resumed."""
    world = _world()
    await _put(world, replace(WRITE, pause_after_failures=1))
    world.runs.add("ing_1", IngestionTaskState.FAILED)
    await world.service.finish_run(KEY, "ing_1")
    await world.service.resume(KEY, actor="u_ops")

    await world.service.finish_run(KEY, "ing_1")
    view, _ = await world.service.get(KEY)

    assert (view["consecutive_failures"], view["state"]) == (0, "active")


async def test_finish_run_repeated_pauses_when_the_first_attempt_died_before_it_could(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kills the mutant that stops at a run already counted, leaving the schedule running."""
    world = _world()
    await _put(world, replace(WRITE, pause_after_failures=2))
    world.runs.add("ing_1", IngestionTaskState.FAILED)
    world.runs.add("ing_2", IngestionTaskState.FAILED)
    await world.service.finish_run(KEY, "ing_1")
    with monkeypatch.context() as patch:
        patch.setattr(world.schedules, "set_paused", _database_down)
        with pytest.raises(HarborUnavailableError):
            await world.service.finish_run(KEY, "ing_2")

    await world.service.finish_run(KEY, "ing_2")
    view, _ = await world.service.get(KEY)

    reason = "Paused after 2 failed runs in a row (connector_auth)"
    assert view["paused"] is not None and view["paused"]["reason"] == reason
    assert world.timers.calls[-1] == ("pause", "nightly", reason)


async def test_finish_run_repeated_pauses_the_timer_the_first_attempt_could_not_reach() -> None:
    """Kills the mutant that stops at a schedule already paused, whose timer keeps firing."""
    world = _world()
    await _put(world, replace(WRITE, pause_after_failures=1))
    world.runs.add("ing_1", IngestionTaskState.FAILED)
    world.timers.unreachable = True
    with pytest.raises(HarborUnavailableError):
        await world.service.finish_run(KEY, "ing_1")
    world.timers.unreachable = False

    await world.service.finish_run(KEY, "ing_1")
    view, _ = await world.service.get(KEY)

    reason = "Paused after 1 failed runs in a row (connector_auth)"
    assert world.timers.calls[-1] == ("pause", "nightly", reason)
    assert view["consecutive_failures"] == 1


async def test_finish_run_ignores_a_run_of_a_deleted_schedule_with_the_same_id() -> None:
    """Its last count may be retried until after the schedule was deleted and created again.

    Kills the mutant that tells the repository only the run's ID, so an old failure pauses
    the new schedule before its first run.
    """
    world = _world()
    world.runs.add(
        "ing_old", IngestionTaskState.FAILED, submitted_at=utc_now() - timedelta(minutes=5)
    )
    await _put(world, replace(WRITE, pause_after_failures=1))

    await world.service.finish_run(KEY, "ing_old")
    view, _ = await world.service.get(KEY)

    assert (view["consecutive_failures"], view["state"]) == (0, "active")
