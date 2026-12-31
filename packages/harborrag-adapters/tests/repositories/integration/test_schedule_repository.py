"""SqlScheduleRepository and the 0050 and 0057 schedule migrations against SQLite."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import IntegrityError

from harborrag_adapters.repositories.database.control_plane.migrations import (
    _build_config,
    run_migrations,
)
from harborrag_adapters.repositories.database.control_plane.schedules import (
    _COUNTED_RUN_LIMIT,
    SqlScheduleRepository,
)
from harborrag_adapters.repositories.database.control_plane.schemas_schedules import ScheduleRow
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_core.contracts.errors import (
    HarborPreconditionFailedError,
    HarborValidationError,
    ScheduleIdTakenError,
)
from harborrag_core.domain.schedule import (
    QUEUE_WAIT_LIMIT,
    RECENT_SLOT_LIMIT,
    EndedRun,
    Schedule,
    ScheduleFilter,
    SchedulePause,
    ScheduleSlot,
)

pytestmark = [pytest.mark.integration, pytest.mark.whitebox]

_CREATED = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
_DUE = _CREATED + timedelta(hours=2)
_NEXT_DUE = _CREATED + timedelta(hours=3)
_PAUSE = SchedulePause(reason="maintenance window", by="u_alex", at=_CREATED)


def _schedule(
    schedule_id: str,
    *,
    tenant_id: str = "acme",
    connection_id: str = "wiki",
    created_at: datetime = _CREATED,
) -> Schedule:
    return Schedule(
        tenant_id=tenant_id,
        schedule_id=schedule_id,
        project_id="demo",
        connection_id=connection_id,
        interval_seconds=3600,
        created_by="u_alex",
        updated_by="u_alex",
        created_at=created_at,
        updated_at=created_at,
    )


def _slot(minute: int, *, manual: bool = False) -> ScheduleSlot:
    return ScheduleSlot(
        due_at=_CREATED + timedelta(minutes=minute),
        outcome="started",
        manual=manual,
        ingestion_id=f"ing-{minute}",
    )


def _run(minute: int) -> EndedRun:
    """Return the run submitted ``minute`` minutes after the schedule was created."""
    return EndedRun(f"ing-{minute}", _CREATED + timedelta(minutes=minute))


async def _count(
    sessions: SessionFactory, *runs: EndedRun | None, failed: bool = True
) -> list[int]:
    """Count ``runs`` on the ``nightly`` schedule, and return the failures after each."""
    repository = SqlScheduleRepository(sessions)
    return [
        await repository.record_run_outcome(
            tenant_id="acme", schedule_id="nightly", failed=failed, run=run
        )
        for run in runs
    ]


async def _ids(
    repository: SqlScheduleRepository, filters: ScheduleFilter, *, tenant_id: str = "acme"
) -> list[str]:
    page, _ = await repository.page(tenant_id=tenant_id, filters=filters, limit=50, cursor=None)
    return [schedule.schedule_id for schedule in page]


@pytest.mark.asyncio
async def test_put_creates_then_overwrite_keeps_runtime_state(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    created, was_created = await repository.put(
        _schedule("nightly"), expected_version=None, create_only=True
    )
    assert (was_created, created.version, created.state) == (True, 1, "active")
    assert await repository.get(tenant_id="acme", schedule_id="nightly") == created

    next_run_at = _CREATED + timedelta(hours=1)
    await repository.set_next_run_at(
        tenant_id="acme", schedule_id="nightly", next_run_at=next_run_at
    )
    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=True, run=_run(0)
    )
    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=_slot(0))

    change = replace(
        _schedule("nightly"),
        connection_id="tickets",
        interval_seconds=None,
        cron="0 2 * * *",
        timezone="Europe/Paris",
        mode="force",
        description="Nightly full refresh",
        created_by="u_sam",
        updated_by="u_sam",
        created_at=_CREATED + timedelta(days=3),
    )
    stored, was_created = await repository.put(change, expected_version=1, create_only=False)

    assert not was_created
    assert stored == await repository.get(tenant_id="acme", schedule_id="nightly")
    assert (stored.connection_id, stored.cron, stored.interval_seconds) == (
        "tickets",
        "0 2 * * *",
        None,
    )
    assert (stored.timezone, stored.mode, stored.description) == (
        "Europe/Paris",
        "force",
        "Nightly full refresh",
    )
    assert (stored.version, stored.updated_by, stored.created_by) == (2, "u_sam", "u_alex")
    assert stored.created_at == _CREATED
    assert stored.updated_at > _CREATED
    assert (stored.consecutive_failures, stored.next_run_at) == (1, next_run_at)
    assert not await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    slots = await repository.recent_slots(tenant_id="acme", schedule_ids=["nightly"], limit=5)
    assert slots == {"nightly": [_slot(0)]}


@pytest.mark.asyncio
async def test_put_overwrite_keeps_a_pause(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=False)
    await repository.set_paused(
        tenant_id="acme", schedule_id="nightly", paused=_PAUSE, actor="u_alex"
    )

    stored, _ = await repository.put(
        replace(_schedule("nightly"), jitter_seconds=30), expected_version=2, create_only=False
    )

    assert (stored.version, stored.paused, stored.jitter_seconds) == (3, _PAUSE, 30)


@pytest.mark.asyncio
async def test_put_create_only_on_an_existing_schedule_is_refused(
    sessions: SessionFactory,
) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)

    with pytest.raises(ScheduleIdTakenError):
        await repository.put(_schedule("nightly"), expected_version=None, create_only=True)

    stored = await repository.get(tenant_id="acme", schedule_id="nightly")
    assert stored is not None and stored.version == 1


@pytest.mark.asyncio
async def test_put_checks_the_expected_version(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    with pytest.raises(HarborPreconditionFailedError):
        await repository.put(_schedule("nightly"), expected_version=1, create_only=False)
    assert await repository.get(tenant_id="acme", schedule_id="nightly") is None

    await repository.put(_schedule("nightly"), expected_version=None, create_only=False)
    with pytest.raises(HarborPreconditionFailedError):
        await repository.put(_schedule("nightly"), expected_version=7, create_only=False)

    stored, was_created = await repository.put(
        _schedule("nightly"), expected_version=1, create_only=False
    )
    assert (was_created, stored.version) == (False, 2)


@pytest.mark.asyncio
async def test_page_walks_newest_first_with_a_cursor(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    later = _CREATED + timedelta(minutes=5)
    for schedule in (
        _schedule("oldest", created_at=_CREATED),
        _schedule("tie-b", created_at=later),
        _schedule("tie-a", created_at=later),
        _schedule("newest", created_at=_CREATED + timedelta(minutes=9)),
        _schedule("middle", created_at=_CREATED + timedelta(minutes=1)),
    ):
        await repository.put(schedule, expected_version=None, create_only=True)

    listed: list[list[str]] = []
    cursor: str | None = None
    while True:
        page, cursor = await repository.page(
            tenant_id="acme", filters=ScheduleFilter(), limit=2, cursor=cursor
        )
        listed.append([schedule.schedule_id for schedule in page])
        if cursor is None:
            break

    assert listed == [["newest", "tie-a"], ["tie-b", "middle"], ["oldest"]]


@pytest.mark.parametrize(
    "cursor",
    [
        "not a cursor",
        base64.urlsafe_b64encode(b'{"created_at":"2026-11-01"}').decode(),
        base64.urlsafe_b64encode(b'["2026-11-01T08:00:00","nightly"]').decode(),
        base64.urlsafe_b64encode(b'["2026-11-01T08:00:00+00:00",""]').decode(),
    ],
)
@pytest.mark.asyncio
async def test_page_refuses_a_malformed_cursor(sessions: SessionFactory, cursor: str) -> None:
    repository = SqlScheduleRepository(sessions)

    with pytest.raises(HarborValidationError) as caught:
        await repository.page(tenant_id="acme", filters=ScheduleFilter(), limit=2, cursor=cursor)

    assert caught.value.details == {"field": "cursor"}


@pytest.mark.asyncio
async def test_page_applies_every_filter(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    for schedule in (
        _schedule("wiki-hourly"),
        _schedule("tickets-hourly", connection_id="tickets"),
        replace(_schedule("other-project"), project_id="sales"),
    ):
        await repository.put(schedule, expected_version=None, create_only=True)
    await repository.set_next_run_at(
        tenant_id="acme", schedule_id="wiki-hourly", next_run_at=_CREATED + timedelta(minutes=10)
    )
    await repository.set_next_run_at(
        tenant_id="acme", schedule_id="tickets-hourly", next_run_at=_CREATED + timedelta(hours=5)
    )
    await repository.set_paused(
        tenant_id="acme", schedule_id="other-project", paused=_PAUSE, actor="u_alex"
    )

    assert sorted(await _ids(repository, ScheduleFilter(project_id="demo"))) == [
        "tickets-hourly",
        "wiki-hourly",
    ]
    assert await _ids(repository, ScheduleFilter(project_id="demo", connection_id="tickets")) == [
        "tickets-hourly"
    ]
    assert len(await _ids(repository, ScheduleFilter(operation="start_ingestion"))) == 3
    assert await _ids(repository, ScheduleFilter(state="paused")) == ["other-project"]
    assert sorted(await _ids(repository, ScheduleFilter(state="active"))) == [
        "tickets-hourly",
        "wiki-hourly",
    ]
    assert await _ids(repository, ScheduleFilter(due_before=_CREATED + timedelta(hours=1))) == [
        "wiki-hourly"
    ]


@pytest.mark.asyncio
async def test_set_paused_changes_state_once_and_resume_clears_failures(
    sessions: SessionFactory,
) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    await repository.set_next_run_at(
        tenant_id="acme", schedule_id="nightly", next_run_at=_CREATED + timedelta(hours=1)
    )
    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=True, run=_run(0)
    )

    paused = await repository.set_paused(
        tenant_id="acme", schedule_id="nightly", paused=_PAUSE, actor="u_sam"
    )
    assert paused is not None
    assert (paused.state, paused.paused, paused.next_run_at) == ("paused", _PAUSE, None)
    assert (paused.version, paused.updated_by, paused.consecutive_failures) == (2, "u_sam", 1)

    again = await repository.set_paused(
        tenant_id="acme",
        schedule_id="nightly",
        paused=replace(_PAUSE, reason="another reason"),
        actor="u_kim",
    )
    assert again == paused

    resumed = await repository.set_paused(
        tenant_id="acme", schedule_id="nightly", paused=None, actor="u_kim"
    )
    assert resumed is not None
    assert (resumed.state, resumed.paused, resumed.consecutive_failures) == ("active", None, 0)
    assert (resumed.version, resumed.updated_by) == (3, "u_kim")

    unchanged = await repository.set_paused(
        tenant_id="acme", schedule_id="nightly", paused=None, actor="u_alex"
    )
    assert unchanged == resumed
    assert (
        await repository.set_paused(
            tenant_id="acme", schedule_id="missing", paused=_PAUSE, actor="u_alex"
        )
        is None
    )


@pytest.mark.asyncio
async def test_record_run_outcome_counts_failures_in_a_row(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    assert await _count(sessions, _run(1)) == [0]
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)

    counts = [
        *await _count(sessions, _run(1), _run(2)),
        *await _count(sessions, _run(3), failed=False),
        *await _count(sessions, _run(4)),
    ]

    assert counts == [1, 2, 0, 1]


@pytest.mark.asyncio
async def test_record_run_outcome_counts_each_run_once(sessions: SessionFactory) -> None:
    """A repeat changes nothing, also after other runs were counted, and a resume forgets none.

    Kills the mutants: only the last run remembered, only failed runs remembered, and the
    remembered runs cleared with the count. A refused start has no run, so each one counts.
    """
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)

    counts = await _count(sessions, _run(1), _run(1), _run(2), _run(1))
    refused = await _count(sessions, None, None)
    reset = [
        *await _count(sessions, _run(3), failed=False),
        *await _count(sessions, _run(4)),
        *await _count(sessions, _run(3), failed=False),
    ]
    for paused in (_PAUSE, None):
        await repository.set_paused(
            tenant_id="acme", schedule_id="nightly", paused=paused, actor="u_alex"
        )

    assert counts == [1, 1, 2, 2]
    assert refused == [3, 4]
    assert reset == [0, 1, 1]
    assert await _count(sessions, _run(4)) == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [(0, 1), (1, 0)], ids=["in-order", "second-run-counted-first"])
async def test_record_run_outcome_never_counts_a_forgotten_run_again(
    sessions: SessionFactory, first: tuple[int, int]
) -> None:
    """The schedule remembers a bounded number of runs, and the older ones stay counted.

    Two followers may count their runs in another order than the runs were submitted in.

    Kills the mutants: every run remembered, so the row grows for as long as it is used; a
    forgotten run counted again; and the run counted first forgotten, not the one submitted
    first, so the later one of two swapped runs counts again.
    """
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    runs = [_run(minute) for minute in (*first, *range(2, _COUNTED_RUN_LIMIT + 1))]

    counts = await _count(sessions, *runs)
    repeated = await _count(sessions, *runs)

    assert counts == list(range(1, len(runs) + 1))
    assert set(repeated) == {len(runs)}
    async with sessions() as session:
        remembered = await session.scalar(sa.select(ScheduleRow.counted_runs))
    assert remembered is not None
    assert [entry.split()[-1] for entry in remembered] == [
        f"ing-{minute}" for minute in range(1, _COUNTED_RUN_LIMIT + 1)
    ]


@pytest.mark.asyncio
async def test_record_run_outcome_ignores_a_run_of_a_deleted_schedule_with_the_same_id(
    sessions: SessionFactory,
) -> None:
    """Its count can be retried for hours, long enough to delete and create the schedule again.

    A schedule only put again keeps its creation time, so its running run still counts.

    Kills the mutant that counts by the schedule's ID alone.
    """
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    await repository.put(
        _schedule("nightly", created_at=_CREATED + timedelta(minutes=5)),
        expected_version=None,
        create_only=False,
    )
    still_its_own = await _count(sessions, _run(1))

    await repository.delete(tenant_id="acme", schedule_id="nightly")
    await repository.put(
        _schedule("nightly", created_at=_CREATED + timedelta(minutes=5)),
        expected_version=None,
        create_only=True,
    )

    assert still_its_own == [1]
    assert await _count(sessions, _run(4), _run(5)) == [0, 1]


@pytest.mark.asyncio
async def test_record_run_outcome_counts_every_one_of_several_runs_at_once(
    sessions: SessionFactory,
) -> None:
    """SQLite ignores ``FOR UPDATE``, so the count takes its writer lock before it reads.

    Kills the mutant that only reads with ``FOR UPDATE``: two counts read the same row and
    one is lost.
    """
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)

    counts = await asyncio.gather(*(_count(sessions, _run(minute)) for minute in range(8)))

    assert sorted(count for (count,) in counts) == list(range(1, 9))


@pytest.mark.asyncio
async def test_claim_queue_lets_one_slot_wait_until_released(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)

    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    assert not await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    await repository.release_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)

    assert not await repository.claim_queue(tenant_id="acme", schedule_id="missing", due_at=_DUE)
    await repository.release_queue(tenant_id="acme", schedule_id="missing", due_at=_DUE)


@pytest.mark.asyncio
async def test_release_queue_frees_only_the_place_of_its_own_slot(
    sessions: SessionFactory,
) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)

    await repository.release_queue(tenant_id="acme", schedule_id="nightly", due_at=_NEXT_DUE)
    held = await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_NEXT_DUE)
    await repository.release_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    async with sessions() as session:
        marks = (
            await session.execute(sa.select(ScheduleRow.queued_at, ScheduleRow.queued_due_at))
        ).one()

    assert not held
    assert tuple(marks) == (None, None)


@pytest.mark.asyncio
async def test_claim_queue_refuses_a_slot_already_recorded(sessions: SessionFactory) -> None:
    """A start that timed out may claim after its slot was settled; nothing would wait then.

    A manual slot of the same moment is another one, so it does not block the claim.
    """
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    settled = ScheduleSlot(due_at=_DUE, outcome="skipped", reason="start_failed")
    manual = ScheduleSlot(due_at=_NEXT_DUE, outcome="started", manual=True, ingestion_id="ing-1")
    for slot in (settled, manual):
        await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=slot)

    assert not await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_NEXT_DUE)


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False], ids=["named", "scheduled-before-the-upgrade"])
async def test_a_mark_that_names_no_slot_holds_until_its_own_slot_releases_it(
    sessions: SessionFactory, named: bool
) -> None:
    """A slot that waited during the upgrade from 2.0 still waits, so no second one may.

    A later slot that failed to start gives back its own place only. The waiting slot then
    releases the mark by its due time, or by none when 2.0 had already scheduled the release.

    Kills the mutants: a mark with no name taken over; one that any release clears; and one
    that no release clears, so later slots are skipped for up to 25 hours.
    """
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    waiting_since = datetime.now(UTC)
    own_due = waiting_since - timedelta(seconds=2) if named else None
    later_due = waiting_since + timedelta(minutes=15)
    async with sessions.begin() as session:
        await session.execute(sa.update(ScheduleRow).values(queued_at=waiting_since))

    async def claim() -> bool:
        return await repository.claim_queue(
            tenant_id="acme", schedule_id="nightly", due_at=later_due
        )

    held = await claim()
    await repository.release_queue(tenant_id="acme", schedule_id="nightly", due_at=later_due)
    still_held = await claim()
    await repository.release_queue(tenant_id="acme", schedule_id="nightly", due_at=own_due)

    assert (held, still_held) == (False, False)
    assert await claim()


@pytest.mark.asyncio
async def test_a_release_that_names_no_slot_leaves_a_named_mark(sessions: SessionFactory) -> None:
    """Kills the mutant that clears every mark when the release names no slot."""
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)

    await repository.release_queue(tenant_id="acme", schedule_id="nightly", due_at=None)

    assert not await repository.claim_queue(
        tenant_id="acme", schedule_id="nightly", due_at=_NEXT_DUE
    )


@pytest.mark.asyncio
async def test_claim_queue_takes_over_a_mark_older_than_the_wait_limit(
    sessions: SessionFactory,
) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)

    async with sessions.begin() as session:
        await session.execute(
            sa.update(ScheduleRow).values(
                queued_at=datetime.now(UTC) - QUEUE_WAIT_LIMIT - timedelta(hours=2)
            )
        )

    assert await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    assert not await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)


@pytest.mark.asyncio
async def test_runtime_writes_leave_the_version_alone(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)

    await repository.set_next_run_at(tenant_id="acme", schedule_id="nightly", next_run_at=_CREATED)
    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=True, run=_run(0)
    )
    await repository.claim_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    await repository.release_queue(tenant_id="acme", schedule_id="nightly", due_at=_DUE)
    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=_slot(0))

    stored = await repository.get(tenant_id="acme", schedule_id="nightly")
    assert stored is not None and stored.version == 1


@pytest.mark.asyncio
async def test_record_slot_keeps_the_newest_slots(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    await repository.put(_schedule("hourly"), expected_version=None, create_only=True)
    total = RECENT_SLOT_LIMIT + 5
    slots = [_slot(minute, manual=minute % 2 == 0) for minute in range(total)]
    for slot in slots:
        await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=slot)
    await repository.record_slot(tenant_id="acme", schedule_id="hourly", slot=_slot(99))
    await repository.record_slot(tenant_id="acme", schedule_id="missing", slot=_slot(0))

    every = await repository.recent_slots(tenant_id="acme", schedule_ids=["nightly"], limit=total)
    newest = await repository.recent_slots(
        tenant_id="acme", schedule_ids=["nightly", "hourly", "missing"], limit=2
    )

    assert every == {"nightly": slots[:4:-1]}
    assert newest == {"nightly": slots[:-3:-1], "hourly": [_slot(99)]}
    assert await repository.recent_slots(tenant_id="acme", schedule_ids=[], limit=2) == {}
    async with sessions() as session:
        stored = await session.scalar(sa.text("SELECT count(*) FROM schedule_slots"))
    assert stored == RECENT_SLOT_LIMIT + 1


@pytest.mark.asyncio
async def test_delete_removes_the_schedule_and_its_slots(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=_slot(0))

    assert await repository.delete(tenant_id="acme", schedule_id="nightly")
    assert not await repository.delete(tenant_id="acme", schedule_id="nightly")

    assert await repository.get(tenant_id="acme", schedule_id="nightly") is None
    async with sessions() as session:
        stored = await session.scalar(sa.text("SELECT count(*) FROM schedule_slots"))
    assert stored == 0


@pytest.mark.asyncio
async def test_list_for_connection_returns_only_that_connection(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    for schedule in (
        _schedule("wiki-hourly"),
        _schedule("wiki-nightly", created_at=_CREATED + timedelta(minutes=1)),
        _schedule("tickets-hourly", connection_id="tickets"),
        replace(_schedule("sales-wiki"), project_id="sales"),
    ):
        await repository.put(schedule, expected_version=None, create_only=True)

    listed = await repository.list_for_connection(
        tenant_id="acme", project_id="demo", connection_id="wiki"
    )

    assert [schedule.schedule_id for schedule in listed] == ["wiki-hourly", "wiki-nightly"]


@pytest.mark.asyncio
async def test_next_runs_takes_the_earliest_active_slot_of_each_connection(
    sessions: SessionFactory,
) -> None:
    repository = SqlScheduleRepository(sessions)
    soon, later = _CREATED + timedelta(minutes=10), _CREATED + timedelta(hours=2)
    for schedule, next_run_at in (
        (_schedule("wiki-hourly"), later),
        (_schedule("wiki-nightly"), soon),
        (_schedule("wiki-unset"), None),
        (_schedule("tickets-paused", connection_id="tickets"), soon),
        (_schedule("files-unset", connection_id="files"), None),
        (_schedule("wiki-theirs", tenant_id="globex"), _CREATED),
        (replace(_schedule("sales-wiki"), project_id="sales"), _CREATED),
    ):
        await repository.put(schedule, expected_version=None, create_only=True)
        await repository.set_next_run_at(
            tenant_id=schedule.tenant_id,
            schedule_id=schedule.schedule_id,
            next_run_at=next_run_at,
        )
    await repository.set_paused(
        tenant_id="acme", schedule_id="tickets-paused", paused=_PAUSE, actor="u_alex"
    )
    await repository.set_next_run_at(
        tenant_id="acme", schedule_id="tickets-paused", next_run_at=soon
    )

    found = await repository.next_runs(
        tenant_id="acme",
        connections=[("demo", "wiki"), ("demo", "tickets"), ("demo", "files"), ("demo", "none")],
    )

    assert found == {("demo", "wiki"): soon}
    assert found[("demo", "wiki")].tzinfo is not None
    assert await repository.next_runs(tenant_id="acme", connections=[]) == {}


@pytest.mark.asyncio
async def test_each_tenant_sees_only_its_own_schedule(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    await repository.put(
        _schedule("nightly", tenant_id="globex"), expected_version=None, create_only=True
    )
    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=_slot(1))
    await repository.record_slot(tenant_id="globex", schedule_id="nightly", slot=_slot(2))

    assert await repository.delete(tenant_id="globex", schedule_id="nightly")

    acme = await repository.get(tenant_id="acme", schedule_id="nightly")
    assert acme is not None and acme.tenant_id == "acme"
    assert await repository.get(tenant_id="globex", schedule_id="nightly") is None
    assert await _ids(repository, ScheduleFilter()) == ["nightly"]
    assert await _ids(repository, ScheduleFilter(), tenant_id="globex") == []
    assert await repository.recent_slots(tenant_id="acme", schedule_ids=["nightly"], limit=5) == {
        "nightly": [_slot(1)]
    }
    assert (
        await repository.recent_slots(tenant_id="globex", schedule_ids=["nightly"], limit=5) == {}
    )


def test_0050_downgrade_drops_the_schedule_tables_and_upgrade_restores_them(
    tmp_path: Path,
) -> None:
    dsn = f"sqlite+aiosqlite:///{tmp_path / 'control.db'}"
    run_migrations(dsn)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'control.db'}")
    tables = {"schedules", "schedule_slots"}
    try:
        assert tables <= set(sa.inspect(engine).get_table_names())

        command.downgrade(_build_config(dsn), "0049")
        assert not tables & set(sa.inspect(engine).get_table_names())

        command.upgrade(_build_config(dsn), "head")
        assert tables <= set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_0057_round_trip_keeps_the_schedule_its_slots_and_the_timetable_check(
    tmp_path: Path,
) -> None:
    """Kills the mutants: a NOT NULL column, a downgrade that leaves one, and a table copy.

    A copy of ``schedules`` on SQLite would drop the check that a schedule has exactly one
    of ``interval_seconds`` and ``cron``.
    """
    dsn = f"sqlite+aiosqlite:///{tmp_path / 'control.db'}"
    config = _build_config(dsn)
    command.upgrade(config, "0056")
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'control.db'}")
    added = {"queued_due_at", "counted_runs"}

    def columns() -> set[str]:
        return {column["name"] for column in sa.inspect(engine).get_columns("schedules")}

    try:
        with engine.begin() as connection:
            connection.execute(sa.text(_SCHEDULE_AT_0056))
            connection.execute(sa.text(_SLOT_AT_0056))

        command.upgrade(config, "0057")
        assert added <= columns()
        command.downgrade(config, "0056")
        assert not added & columns()

        with engine.begin() as connection:
            for table in ("schedules", "schedule_slots"):
                assert connection.scalar(sa.text(f"SELECT count(*) FROM {table}")) == 1
            with pytest.raises(IntegrityError, match="ck_schedules_timetable"):
                connection.execute(sa.text("UPDATE schedules SET cron = '0 2 * * *'"))
        command.upgrade(config, "head")
        assert added <= columns()
    finally:
        engine.dispose()


_SCHEDULE_AT_0056 = """
INSERT INTO schedules (
    tenant_id, schedule_id, project_id, connection_id, operation, mode, interval_seconds,
    timezone, jitter_seconds, if_running, catch_up, pause_after_failures,
    consecutive_failures, version, created_by, updated_by, created_at, updated_at
) VALUES (
    'acme', 'nightly', 'demo', 'wiki', 'start_ingestion', 'incremental', 3600,
    'UTC', 0, 'queue', 0, 3, 1, 1, 'u_alex', 'u_alex', '2026-11-01', '2026-11-01'
)
"""
_SLOT_AT_0056 = """
INSERT INTO schedule_slots (
    tenant_id, schedule_id, due_at, outcome, manual, ingestion_id, recorded_at
) VALUES ('acme', 'nightly', '2026-11-01', 'started', 0, 'ing-0', '2026-11-01')
"""


@pytest.mark.asyncio
async def test_a_started_slot_sets_last_run_at_and_other_outcomes_do_not(
    sessions: SessionFactory,
) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    skipped = ScheduleSlot(due_at=_CREATED, outcome="skipped", reason="already_running")

    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=skipped)
    stored_before = await repository.get(tenant_id="acme", schedule_id="nightly")
    assert stored_before is not None
    before_start = stored_before.last_run_at
    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=_slot(1))
    stored = await repository.get(tenant_id="acme", schedule_id="nightly")

    assert before_start is None
    assert stored is not None and stored.last_run_at is not None


@pytest.mark.asyncio
async def test_a_successful_run_sets_last_success_at_and_a_failure_keeps_it(
    sessions: SessionFactory,
) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=True, run=None
    )
    failed_only = await repository.get(tenant_id="acme", schedule_id="nightly")

    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=False, run=None
    )
    succeeded = await repository.get(tenant_id="acme", schedule_id="nightly")
    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=True, run=None
    )
    failed_again = await repository.get(tenant_id="acme", schedule_id="nightly")

    assert failed_only is not None and failed_only.last_success_at is None
    assert succeeded is not None and succeeded.last_success_at is not None
    assert failed_again is not None
    assert failed_again.last_success_at == succeeded.last_success_at


@pytest.mark.asyncio
async def test_run_times_are_event_times_in_utc_and_never_move_back(
    sessions: SessionFactory,
) -> None:
    """Kills the mutants: the recording time stored, and the last recorded event winning."""
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    late = (_CREATED + timedelta(hours=5)).astimezone(timezone(timedelta(hours=7)))
    early = _CREATED + timedelta(hours=1)

    for minute, event_at in ((1, late), (2, early)):
        await repository.record_slot(
            tenant_id="acme", schedule_id="nightly", slot=_slot(minute), started_at=event_at
        )
        await repository.record_run_outcome(
            tenant_id="acme",
            schedule_id="nightly",
            failed=False,
            run=replace(_run(minute), completed_at=event_at),
        )
        stored = await repository.get(tenant_id="acme", schedule_id="nightly")

        assert stored is not None
        assert stored.last_run_at == stored.last_success_at == late
        assert stored.last_run_at is not None
        assert stored.last_run_at.utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_run_times_fall_back_to_the_recording_time(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    before = datetime.now(UTC)

    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=_slot(1))
    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=False, run=_run(1)
    )
    stored = await repository.get(tenant_id="acme", schedule_id="nightly")

    assert stored is not None
    assert stored.last_run_at is not None and stored.last_success_at is not None
    assert before <= stored.last_run_at <= stored.last_success_at <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_an_overwrite_keeps_the_run_times(sessions: SessionFactory) -> None:
    repository = SqlScheduleRepository(sessions)
    await repository.put(_schedule("nightly"), expected_version=None, create_only=True)
    await repository.record_slot(tenant_id="acme", schedule_id="nightly", slot=_slot(1))
    await repository.record_run_outcome(
        tenant_id="acme", schedule_id="nightly", failed=False, run=None
    )
    before = await repository.get(tenant_id="acme", schedule_id="nightly")

    await repository.put(
        replace(_schedule("nightly"), cron="0 2 * * *", interval_seconds=None),
        expected_version=1,
        create_only=False,
    )
    after = await repository.get(tenant_id="acme", schedule_id="nightly")

    assert before is not None and after is not None
    assert (after.cron, after.last_run_at, after.last_success_at) == (
        "0 2 * * *",
        before.last_run_at,
        before.last_success_at,
    )


def test_0059_adds_the_run_time_columns_and_downgrade_drops_them(tmp_path: Path) -> None:
    dsn = f"sqlite+aiosqlite:///{tmp_path / 'control.db'}"
    command.upgrade(_build_config(dsn), "0058")
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'control.db'}")
    columns = {"last_run_at", "last_success_at"}

    def present() -> set[str]:
        return {column["name"] for column in sa.inspect(engine).get_columns("schedules")}

    try:
        assert not columns & present()
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO schedules "
                    "(tenant_id, schedule_id, project_id, connection_id, operation, mode, "
                    "cron, timezone, jitter_seconds, if_running, catch_up, pause_after_failures, "
                    "consecutive_failures, version, created_by, updated_by, created_at, updated_at) "
                    "VALUES ('acme', 'existing', 'demo', 'tickets', 'start_ingestion', "
                    "'incremental', '0 * * * *', 'UTC', 0, 'skip', 0, 3, 0, 1, "
                    "'admin', 'admin', '2026-01-01', '2026-01-01')"
                )
            )
        command.upgrade(_build_config(dsn), "head")
        assert columns <= present()
        with engine.connect() as connection:
            assert connection.execute(
                sa.text("SELECT schedule_id, last_run_at, last_success_at FROM schedules")
            ).one() == ("existing", None, None)

        command.downgrade(_build_config(dsn), "0058")
        assert not columns & present()
        with engine.connect() as connection:
            assert connection.execute(
                sa.text("SELECT schedule_id FROM schedules")
            ).scalar_one() == ("existing")

        command.upgrade(_build_config(dsn), "head")
        assert columns <= present()
    finally:
        engine.dispose()
