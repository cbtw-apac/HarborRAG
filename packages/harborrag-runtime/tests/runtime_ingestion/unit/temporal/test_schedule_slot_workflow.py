"""The schedule slot workflow on the Temporal test server, run by the API's slot worker."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment

from harborrag_core.domain.schedule import Schedule
from harborrag_runtime.application.control_plane.schedule_models import (
    ScheduleKey,
    SlotAttempt,
    SlotStart,
)
from harborrag_runtime.config.temporal import TemporalRuntimeConfig
from harborrag_runtime.temporal.schedule_slots import (
    LONGEST_WAIT,
    POLLS_PER_RUN,
    SETTLE_ATTEMPTS,
    ScheduleSlotInput,
    ScheduleSlotWorkflow,
    run_schedule_slot_worker,
)
from harborrag_runtime.temporal.schedule_timers import TemporalScheduleTimers

pytestmark = [pytest.mark.graybox, pytest.mark.asyncio]

QUEUE = "harborrag-schedules-test"


@dataclass
class _Schedules:
    """Schedule use cases the slot activities call, scripted per test.

    Args:
        starts: What each ``run_slot`` call returns, in order; an exception is raised.
        settles: What each ``settle_failed_slot`` call returns, in the same way.
        polls_until_ended: ``run_ended`` checks of a run before it reports the run ended.
        refresh_fails: Make ``refresh_next_run`` fail.
    """

    starts: list[SlotStart | Exception] = field(default_factory=list)
    settles: list[SlotStart | Exception] = field(default_factory=list)
    polls_until_ended: dict[str, int] = field(default_factory=dict)
    refresh_fails: bool = False
    attempts: list[SlotAttempt] = field(default_factory=list)
    due_at: list[datetime] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    finished: list[str] = field(default_factory=list)
    refreshed: int = 0
    released: int = 0
    settled: list[SlotAttempt] = field(default_factory=list)

    async def run_slot(
        self,
        key: ScheduleKey,
        *,
        due_at: datetime,
        attempt: SlotAttempt,
        fired_at: datetime | None = None,
        workflow_started_at: datetime | None = None,
    ) -> SlotStart:
        assert key == ScheduleKey("acme", "nightly")
        assert fired_at is not None and fired_at >= due_at
        self.attempts.append(attempt)
        self.due_at.append(due_at)
        start = self.starts.pop(0)
        if isinstance(start, Exception):
            raise start
        return start

    async def settle_failed_slot(
        self, key: ScheduleKey, *, due_at: datetime, attempt: SlotAttempt
    ) -> SlotStart:
        assert due_at == self.due_at[-1]
        self.settled.append(attempt)
        settled = self.settles.pop(0)
        if isinstance(settled, Exception):
            raise settled
        return settled

    async def refresh_next_run(self, key: ScheduleKey) -> None:
        self.refreshed += 1
        if self.refresh_fails:
            raise RuntimeError("database down")

    async def run_ended(self, key: ScheduleKey, ingestion_id: str) -> bool:
        self.checked.append(ingestion_id)
        return self.checked.count(ingestion_id) >= self.polls_until_ended.get(ingestion_id, 1)

    async def finish_run(self, key: ScheduleKey, ingestion_id: str) -> None:
        self.finished.append(ingestion_id)

    async def release_waiting_slot(self, key: ScheduleKey) -> None:
        self.released += 1


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    """Provide a time-skipping server for workflow polling tests."""
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as error:  # pragma: no cover - depends on the test-server download
        pytest.skip(f"Temporal test server unavailable: {error}")
    try:
        yield env
    finally:
        await env.shutdown()


@pytest_asyncio.fixture
async def schedule_environment() -> AsyncIterator[WorkflowEnvironment]:
    """Run overlap tests against a local Temporal server with native schedules."""
    try:
        env = await WorkflowEnvironment.start_local()
    except Exception as error:  # pragma: no cover - depends on the local server download
        pytest.skip(f"Temporal local server unavailable: {error}")
    try:
        yield env
    finally:
        await env.shutdown()


async def _run(
    environment: WorkflowEnvironment, schedules: _Schedules, request: ScheduleSlotInput
) -> BaseException | None:
    """Run one slot workflow on the production slot worker, then stop the worker."""
    worker = asyncio.create_task(
        run_schedule_slot_worker(
            environment.client,
            schedules,
            task_queue=QUEUE,
            config=TemporalRuntimeConfig(),
        )
    )
    try:
        await environment.client.execute_workflow(
            ScheduleSlotWorkflow.run,
            request,
            id=f"harborrag-schedule-slot:acme:nightly-{uuid.uuid4()}",
            task_queue=QUEUE,
        )
    except WorkflowFailureError as error:
        return error
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    return None


SLOT = ScheduleSlotInput(tenant_id="acme", schedule_id="nightly")


async def test_temporal_schedule_skips_overlapping_slot(
    schedule_environment: WorkflowEnvironment,
) -> None:
    """Observe native skips while the original workflow follows a running ingestion."""
    schedules = _Schedules(
        starts=[SlotStart("started", "ing_1")], polls_until_ended={"ing_1": 10_000}
    )
    timers = TemporalScheduleTimers(schedule_environment.client, task_queue=QUEUE)
    worker = asyncio.create_task(
        run_schedule_slot_worker(
            schedule_environment.client, schedules, task_queue=QUEUE, config=TemporalRuntimeConfig()
        )
    )
    schedule = Schedule(
        tenant_id="acme",
        schedule_id="nightly",
        project_id="demo",
        connection_id="demo-tickets",
        interval_seconds=3,
    )
    created = False
    try:
        await timers.put(schedule, catch_up_window_seconds=60)
        created = True
        await schedule_environment.sleep(timedelta(seconds=12))
        description = await schedule_environment.client.get_schedule_handle(
            "harborrag-schedule:acme:nightly"
        ).describe()
        assert schedules.attempts == [SlotAttempt.DUE]
        assert description.info.num_actions_skipped_overlap > 0
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        if created:
            await timers.delete("acme", "nightly")


async def test_temporal_schedule_runs_one_buffered_slot(
    schedule_environment: WorkflowEnvironment,
) -> None:
    """Execute a buffered firing once the first workflow completes."""
    timers = TemporalScheduleTimers(schedule_environment.client, task_queue=QUEUE)
    next_runs: list[datetime] = []

    class ObservedTimers(_Schedules):
        async def refresh_next_run(self, key: ScheduleKey) -> None:
            """Read the next real Temporal action each time the workflow refreshes."""
            next_run = await timers.next_run_at(key.tenant_id, key.schedule_id)
            assert next_run is not None
            next_runs.append(next_run)

    schedules = ObservedTimers(starts=[SlotStart("started", "ing_1"), SlotStart("skipped")])
    worker = asyncio.create_task(
        run_schedule_slot_worker(
            schedule_environment.client, schedules, task_queue=QUEUE, config=TemporalRuntimeConfig()
        )
    )
    schedule = Schedule(
        tenant_id="acme",
        schedule_id="nightly",
        project_id="demo",
        connection_id="demo-tickets",
        interval_seconds=3,
        if_running="queue",
    )
    created = False
    try:
        await timers.put(schedule, catch_up_window_seconds=60)
        created = True
        deadline = asyncio.get_running_loop().time() + 40
        while len(schedules.attempts) < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.5)
        assert schedules.attempts[:2] == [SlotAttempt.DUE, SlotAttempt.DUE]
        assert schedules.finished == ["ing_1"]
        assert len(next_runs) >= 2
        assert next_runs[1] > next_runs[0]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        if created:
            await timers.delete("acme", "nightly")


async def test_a_started_slot_follows_its_run_and_counts_it_once(
    environment: WorkflowEnvironment,
) -> None:
    """Refresh timer metadata at start and completion while counting the run once."""
    schedules = _Schedules(starts=[SlotStart("started", "ing_1")], polls_until_ended={"ing_1": 3})

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.attempts == [SlotAttempt.DUE]
    assert schedules.checked == ["ing_1", "ing_1", "ing_1"]
    assert schedules.finished == ["ing_1"]
    assert (schedules.refreshed, schedules.released) == (2, 0)


async def test_a_queued_slot_starts_after_the_blocking_run_ends(
    environment: WorkflowEnvironment,
) -> None:
    """Wait through successive blockers before following the accepted ingestion."""
    schedules = _Schedules(
        starts=[
            SlotStart("queued", "ing_busy"),
            SlotStart("queued", "ing_next"),
            SlotStart("started", "ing_3"),
        ],
        polls_until_ended={"ing_busy": 2},
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.attempts == [SlotAttempt.DUE, SlotAttempt.AFTER_WAIT, SlotAttempt.AFTER_WAIT]
    assert len(set(schedules.due_at)) == 1
    assert schedules.checked == ["ing_busy", "ing_busy", "ing_next", "ing_3"]
    assert schedules.finished == ["ing_3"]
    assert (schedules.refreshed, schedules.released) == (2, 0)


async def test_a_waiting_slot_gives_its_place_back_after_a_day(
    environment: WorkflowEnvironment,
) -> None:
    """Release an abandoned queue reservation at its deadline."""
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy")], polls_until_ended={"ing_busy": 10_000}
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.attempts == [SlotAttempt.DUE]
    assert schedules.released == 1 and schedules.finished == []
    assert len(schedules.checked) < LONGEST_WAIT.total_seconds() / 300 + 5


async def test_a_failed_start_is_recorded_once_the_database_answers_again(
    environment: WorkflowEnvironment,
) -> None:
    """The start itself is never repeated, but its record is, and the next time is stored.

    Kills the mutants: the failure ending the workflow, so the night's run is lost with no
    record; and a second start, which would find its own run and record a skip.
    """
    down = RuntimeError("database down")
    schedules = _Schedules(starts=[down], settles=[down, down, down, down, SlotStart("skipped")])

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.attempts == [SlotAttempt.DUE]
    assert schedules.settled == [SlotAttempt.DUE] * 5
    assert (schedules.refreshed, schedules.finished) == (1, [])


async def test_a_run_registered_by_a_failed_start_is_followed(
    environment: WorkflowEnvironment,
) -> None:
    """Recovery starts such a run later, and its outcome counts like any other.

    Kills the mutant that drops the run the settling found.
    """
    schedules = _Schedules(
        starts=[RuntimeError("workflow service down")], settles=[SlotStart("started", "ing_1")]
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.finished == ["ing_1"]


async def test_a_start_that_fails_after_the_wait_is_settled_and_followed_too(
    environment: WorkflowEnvironment,
) -> None:
    """Recover an accepted run after a queued start loses its response."""
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy"), RuntimeError("workflow service down")],
        settles=[SlotStart("started", "ing_2")],
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.settled == [SlotAttempt.AFTER_WAIT]
    assert (schedules.finished, schedules.released) == (["ing_2"], 0)


async def test_a_waiting_slot_gives_its_place_back_when_nothing_can_be_recorded(
    environment: WorkflowEnvironment,
) -> None:
    """Clear the reservation even when recovery cannot persist a slot."""
    down = RuntimeError("database down")
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy"), down], settles=[down] * SETTLE_ATTEMPTS
    )

    assert isinstance(await _run(environment, schedules, SLOT), WorkflowFailureError)

    assert schedules.attempts == [SlotAttempt.DUE, SlotAttempt.AFTER_WAIT]
    assert len(schedules.settled) == SETTLE_ATTEMPTS
    assert schedules.released == 1


@pytest.mark.parametrize("outcome", ["skipped", "ignored"])
async def test_a_slot_that_did_not_start_ends(
    environment: WorkflowEnvironment, outcome: Any
) -> None:
    """Bound refresh retries and avoid following an unstarted run."""
    schedules = _Schedules(starts=[SlotStart(outcome, "ing_busy")], refresh_fails=True)

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.checked == [] and schedules.finished == []
    assert schedules.refreshed == 3


async def test_a_triggered_run_is_followed_without_a_slot(environment: WorkflowEnvironment) -> None:
    """Follow a manual trigger without producing a second slot."""
    schedules = _Schedules(polls_until_ended={"ing_manual": 2})

    assert (
        await _run(environment, schedules, ScheduleSlotInput("acme", "nightly", "ing_manual"))
        is None
    )

    assert schedules.attempts == [] and schedules.refreshed == 0
    assert schedules.finished == ["ing_manual"]


async def test_a_long_run_is_followed_across_continue_as_new(
    environment: WorkflowEnvironment,
) -> None:
    """Retain the ingestion identity across workflow history rollover."""
    polls = POLLS_PER_RUN + 3
    schedules = _Schedules(polls_until_ended={"ing_long": polls})

    assert (
        await _run(environment, schedules, ScheduleSlotInput("acme", "nightly", "ing_long")) is None
    )

    assert len(schedules.checked) == polls
    assert schedules.finished == ["ing_long"]


async def test_running_slot_refreshes_before_completion(environment: WorkflowEnvironment) -> None:
    """Advance the cached firing during a run lasting several polling intervals."""
    schedules = _Schedules(starts=[SlotStart("started", "ing_1")], polls_until_ended={"ing_1": 5})
    assert await _run(environment, schedules, SLOT) is None
    assert schedules.finished == ["ing_1"]
    assert schedules.refreshed == 3
