"""The schedule slot workflow on the Temporal test server, run by the API's slot worker."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest
import pytest_asyncio
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment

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
    ScheduleSlotActivities,
    ScheduleSlotInput,
    ScheduleSlotWorkflow,
    run_schedule_slot_worker,
)

pytestmark = [pytest.mark.graybox, pytest.mark.asyncio]

QUEUE = "harborrag-schedules-test"
OUTAGE_ATTEMPTS = 5
"""Failed calls in a row, more than three quick attempts survive."""
CHECKS_PER_DAY_OF_OUTAGES = 12
"""Checks of a run that fit in ``LONGEST_WAIT`` when each answers on its last attempt, after
about two hours: the last one starts within the day and answers after it."""


@dataclass
class _Schedules:
    """Schedule use cases the slot activities call, scripted per test.

    Args:
        starts: What each ``run_slot`` call returns, in order; an exception is raised.
        settles: What each ``settle_failed_slot`` call returns, in the same way.
        polls_until_ended: ``run_ended`` checks of a run before it reports the run ended.
        refresh_fails: Make ``refresh_next_run`` fail.
        outages: How many calls of ``run_ended``, ``finish_run`` or
            ``release_waiting_slot`` fail before one succeeds.
        failures_per_check: How many calls of ``run_ended`` fail before every answer.
    """

    starts: list[SlotStart | Exception] = field(default_factory=list)
    settles: list[SlotStart | Exception] = field(default_factory=list)
    polls_until_ended: dict[str, int] = field(default_factory=dict)
    refresh_fails: bool = False
    outages: dict[str, int] = field(default_factory=dict)
    failures_per_check: int = 0
    attempts: list[SlotAttempt] = field(default_factory=list)
    due_at: list[datetime] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    finished: list[str] = field(default_factory=list)
    refreshed: int = 0
    released: list[datetime | None] = field(default_factory=list)
    settled: int = 0

    async def run_slot(
        self,
        key: ScheduleKey,
        *,
        due_at: datetime,
        attempt: SlotAttempt,
        fired_at: datetime | None = None,
    ) -> SlotStart:
        assert key == ScheduleKey("acme", "nightly")
        assert fired_at is not None and fired_at >= due_at
        self.attempts.append(attempt)
        self.due_at.append(due_at)
        start = self.starts.pop(0)
        if isinstance(start, Exception):
            raise start
        return start

    async def settle_failed_slot(self, key: ScheduleKey, *, due_at: datetime) -> SlotStart:
        assert due_at == self.due_at[-1]
        self.settled += 1
        settled = self.settles.pop(0)
        if isinstance(settled, Exception):
            raise settled
        return settled

    async def refresh_next_run(self, key: ScheduleKey) -> None:
        self.refreshed += 1
        if self.refresh_fails:
            raise RuntimeError("database down")

    async def run_ended(self, key: ScheduleKey, ingestion_id: str) -> bool:
        self._check("run_ended")
        self.outages["run_ended"] = self.failures_per_check
        self.checked.append(ingestion_id)
        return self.checked.count(ingestion_id) >= self.polls_until_ended.get(ingestion_id, 1)

    async def finish_run(self, key: ScheduleKey, ingestion_id: str) -> None:
        self._check("finish_run")
        self.finished.append(ingestion_id)

    async def release_waiting_slot(self, key: ScheduleKey, due_at: datetime | None) -> None:
        self._check("release_waiting_slot")
        self.released.append(due_at)

    def _check(self, use_case: str) -> None:
        left = self.outages.get(use_case, 0)
        if left:
            self.outages[use_case] = left - 1
            raise RuntimeError("database down")


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as error:  # pragma: no cover - depends on the test-server download
        pytest.skip(f"Temporal test server unavailable: {error}")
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


async def test_a_started_slot_follows_its_run_and_counts_it_once(
    environment: WorkflowEnvironment,
) -> None:
    schedules = _Schedules(starts=[SlotStart("started", "ing_1")], polls_until_ended={"ing_1": 3})

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.attempts == [SlotAttempt.DUE]
    assert schedules.checked == ["ing_1", "ing_1", "ing_1"]
    assert schedules.finished == ["ing_1"]
    assert (schedules.refreshed, schedules.released) == (1, [])


async def test_a_queued_slot_starts_after_the_blocking_run_ends(
    environment: WorkflowEnvironment,
) -> None:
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
    assert (schedules.refreshed, schedules.released) == (1, [])


async def test_a_waiting_slot_gives_its_place_back_after_a_day(
    environment: WorkflowEnvironment,
) -> None:
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy")], polls_until_ended={"ing_busy": 10_000}
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.attempts == [SlotAttempt.DUE]
    assert schedules.released == schedules.due_at and schedules.finished == []
    assert len(schedules.checked) < LONGEST_WAIT.total_seconds() / 300 + 5


async def test_a_waiting_slot_survives_a_database_outage(
    environment: WorkflowEnvironment,
) -> None:
    """Kills the mutant that gives up after three quick checks: the queued run never starts."""
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy"), SlotStart("started", "ing_2")],
        outages={"run_ended": OUTAGE_ATTEMPTS},
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.attempts == [SlotAttempt.DUE, SlotAttempt.AFTER_WAIT]
    assert (schedules.finished, schedules.released) == (["ing_2"], [])


async def test_a_waiting_slot_does_not_start_when_an_outage_outlasts_its_day(
    environment: WorkflowEnvironment,
) -> None:
    """The blocking run ends within the day, but the check that says so answers after it.

    Kills the mutant that looks at the time before the check only, so a slot starts hours
    after it should have given up.
    """
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy"), SlotStart("started", "ing_late")],
        polls_until_ended={"ing_busy": CHECKS_PER_DAY_OF_OUTAGES},
        outages={"run_ended": SETTLE_ATTEMPTS - 1},
        failures_per_check=SETTLE_ATTEMPTS - 1,
    )

    assert await _run(environment, schedules, SLOT) is None

    assert len(schedules.checked) == CHECKS_PER_DAY_OF_OUTAGES
    assert (schedules.attempts, schedules.finished) == ([SlotAttempt.DUE], [])
    assert schedules.released == schedules.due_at


@pytest.mark.parametrize("use_case", ["run_ended", "finish_run"])
async def test_a_followed_run_is_counted_after_a_database_outage(
    environment: WorkflowEnvironment, use_case: str
) -> None:
    """Kills the mutants that check the run, or count it, three quick times only."""
    schedules = _Schedules(
        starts=[SlotStart("started", "ing_1")], outages={use_case: OUTAGE_ATTEMPTS}
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.finished == ["ing_1"]


async def test_a_waiting_slot_gives_its_place_back_after_a_database_outage(
    environment: WorkflowEnvironment,
) -> None:
    """Kills the mutant that tries three quick times: later slots stay skipped for an hour."""
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy")],
        polls_until_ended={"ing_busy": 10_000},
        outages={"release_waiting_slot": OUTAGE_ATTEMPTS},
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.released == schedules.due_at


async def test_a_release_scheduled_before_the_upgrade_gives_back_the_unnamed_place() -> None:
    """Kills the mutants that need ``due_at`` or do nothing without it.

    The first fails through every attempt, and both leave the place taken for up to 25 hours.
    """
    schedules = _Schedules()
    recorded = {"tenant_id": "acme", "schedule_id": "nightly", "ingestion_id": None}

    await ScheduleSlotActivities(schedules).release_waiting_slot(ScheduleSlotInput(**recorded))

    assert schedules.released == [None]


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
    assert schedules.settled == 5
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
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy"), RuntimeError("workflow service down")],
        settles=[SlotStart("started", "ing_2")],
    )

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.settled == 1
    assert (schedules.finished, schedules.released) == (["ing_2"], [])


async def test_a_waiting_slot_gives_its_place_back_when_nothing_can_be_recorded(
    environment: WorkflowEnvironment,
) -> None:
    down = RuntimeError("database down")
    schedules = _Schedules(
        starts=[SlotStart("queued", "ing_busy"), down], settles=[down] * SETTLE_ATTEMPTS
    )

    assert isinstance(await _run(environment, schedules, SLOT), WorkflowFailureError)

    assert schedules.attempts == [SlotAttempt.DUE, SlotAttempt.AFTER_WAIT]
    assert schedules.settled == SETTLE_ATTEMPTS
    assert schedules.released == schedules.due_at[:1]


@pytest.mark.parametrize("outcome", ["skipped", "ignored"])
async def test_a_slot_that_did_not_start_ends(
    environment: WorkflowEnvironment, outcome: Any
) -> None:
    schedules = _Schedules(starts=[SlotStart(outcome, "ing_busy")], refresh_fails=True)

    assert await _run(environment, schedules, SLOT) is None

    assert schedules.checked == [] and schedules.finished == []
    assert schedules.refreshed == 3


async def test_a_triggered_run_is_followed_without_a_slot(environment: WorkflowEnvironment) -> None:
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
    polls = POLLS_PER_RUN + 3
    schedules = _Schedules(polls_until_ended={"ing_long": polls})

    assert (
        await _run(environment, schedules, ScheduleSlotInput("acme", "nightly", "ing_long")) is None
    )

    assert len(schedules.checked) == polls
    assert schedules.finished == ["ing_long"]
