"""Control-plane SQLAlchemy repository round-trips on SQLite."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.jobs import SqlJobRepository
from harborrag_adapters.repositories.database.control_plane.leases import SqlLeaseRepository
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.pending_effects import (
    SqlPendingEffectRepository,
)
from harborrag_adapters.repositories.database.control_plane.projects import (
    SqlProjectRepository,
)
from harborrag_adapters.repositories.database.control_plane.secrets import SqlSecretsRepository
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
    HarborSecretDecryptionError,
)
from harborrag_core.contracts.events import HarborEvent
from harborrag_core.domain.job import Job
from harborrag_core.domain.pending_effect import PendingControlPlaneEffect
from harborrag_core.domain.project import Project

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[SessionFactory]:
    """Migrated SQLite-file DB and a session factory, torn down per test."""

    dsn = f"sqlite+aiosqlite:///{tmp_path}/control.db"
    run_migrations(dsn)
    engine = create_control_plane_engine(dsn)
    yield create_session_factory(engine)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_project_repository_roundtrip(sessions: SessionFactory) -> None:
    """Project create/get/list/update/delete against real SQL."""

    repo = SqlProjectRepository(sessions)
    project = Project(id="p1", tenant_id="tenant-a", name="Docs", collection="docs_main")
    await repo.create(project)
    fetched = await repo.get("p1", tenant_ids=None)
    assert fetched == project
    project.name = "Docs v2"
    await repo.update(project)
    updated = await repo.get("p1", tenant_ids=None)
    assert updated is not None and updated.name == "Docs v2"
    assert updated.updated_at >= project.created_at
    assert [p.id for p in await repo.list(tenant_ids=None)] == ["p1"]
    assert updated.version == 2
    with pytest.raises(HarborPreconditionFailedError):
        await repo.update(project, expected_version=1)
    assert (await repo.update(project, expected_version=2)).version == 3
    project.tenant_id = "tenant-b"
    with pytest.raises(HarborConflictError, match="tenant identity is immutable"):
        await repo.update(project)
    await repo.delete("p1", tenant_ids=None)
    assert await repo.get("p1", tenant_ids=None) is None


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_secrets_repository_flags_decryption_failure_as_distinct_from_not_found(
    sessions: SessionFactory,
) -> None:
    """A ref encrypted under a since-rotated key must not be conflated with a missing ref."""

    repo = SqlSecretsRepository(sessions, encryption_key="original-key")
    ref = await repo.put("hunter2", tenant_id="tenant-a")
    assert await repo.resolve(ref, tenant_id="tenant-a") == "hunter2"

    rotated = SqlSecretsRepository(sessions, encryption_key="rotated-key")
    with pytest.raises(HarborSecretDecryptionError, match="cannot be decrypted"):
        await rotated.resolve(ref, tenant_id="tenant-a")

    # A genuinely missing ref still 404s rather than raising the decryption error.
    with pytest.raises(HarborNotFoundError):
        await rotated.resolve("secret://db/does-not-exist", tenant_id="tenant-a")


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_job_repository_roundtrip_and_event_log(sessions: SessionFactory) -> None:
    """Job save/get/list filters + ordered per-job event sequence numbers."""

    repo = SqlJobRepository(sessions)
    job = Job(
        id="j1",
        tenant_id="tenant-a",
        source_id="s1",
        project_id="p1",
        job_type="bulk_ingest",
    )
    await repo.save(job)
    assert await repo.get("j1", tenant_ids=None) == job
    job.status = "running"
    job.attempts = 1
    await repo.save(job)
    assert [j.id for j in await repo.list(status="running", tenant_ids=None)] == ["j1"]
    assert await repo.list(status="failed", tenant_ids=None) == []
    assert [j.id for j in await repo.list(source_id="s1", tenant_ids=None)] == ["j1"]

    await repo.save(
        Job(
            id="j2",
            tenant_id="tenant-a",
            source_id="s1",
            project_id="p1",
            job_type="bulk_ingest",
        )
    )
    assert await repo.count_by_status(tenant_ids=None) == {"running": 1, "queued": 1}

    await repo.append_event(
        "j1", HarborEvent(name="job_status", trace_id="t1", payload={"s": "running"})
    )
    await repo.append_event("j1", HarborEvent(name="job_status", trace_id="t2"))
    async with sessions() as session:
        seqs = list(
            await session.scalars(
                sa.text("SELECT seq FROM job_events WHERE job_id='j1' ORDER BY seq")
            )
        )
    assert seqs == [1, 2]


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_pending_effect_repository_roundtrip_is_oldest_first_and_completion_removes_it(
    sessions: SessionFactory,
) -> None:
    """enqueue/list_pending/complete against real SQL; completion is a hard delete."""

    repo = SqlPendingEffectRepository(sessions)
    # Explicit, distinct timestamps make the ordering assertion independent
    # of enqueue order or the local clock's resolution.
    first = PendingControlPlaneEffect(
        id="eff_1",
        kind="retire_secret",
        payload={"ref": "secret://db/1"},
        created_at=datetime(2026, 8, 12, 0, 0, 1, tzinfo=UTC),
    )
    second = PendingControlPlaneEffect(
        id="eff_2",
        kind="log_activity",
        payload={"id": "act_1", "summary": "Created source 'Docs'"},
        created_at=datetime(2026, 8, 12, 0, 0, 0, tzinfo=UTC),
    )
    await repo.enqueue(first)
    await repo.enqueue(second)

    pending = await repo.list_pending()

    assert [effect.id for effect in pending] == ["eff_2", "eff_1"]  # second is older
    assert pending[0].payload == second.payload
    assert pending[0].created_at <= pending[1].created_at

    await repo.complete("eff_2")

    remaining = await repo.list_pending()
    assert [effect.id for effect in remaining] == ["eff_1"]

    await repo.complete("eff_2")  # already gone: a no-op, not an error
    assert [effect.id for effect in await repo.list_pending()] == ["eff_1"]


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_pending_effects_page_through_a_tie_without_a_gap_or_a_repeat(
    sessions: SessionFactory,
) -> None:
    """Pages follow on from the last effect read, also when it is completed meanwhile.

    Mutants killed: a cursor on ``created_at`` alone, which skips the rest of a tie; an
    offset, which skips an effect once an earlier one is gone.
    """
    repo = SqlPendingEffectRepository(sessions)
    queued_at = datetime(2026, 12, 1, 8, 0, 0, 250_000, tzinfo=UTC)
    for name, delay in (("d", 1), ("c", 0), ("a", 0), ("b", 0)):
        await repo.enqueue(
            PendingControlPlaneEffect(
                name, "retire_secret", {}, created_at=queued_at + timedelta(microseconds=delay)
            )
        )

    first = await repo.list_pending(limit=2)
    await repo.complete("b")
    second = await repo.list_pending(limit=2, after=first[-1])

    assert [effect.id for effect in first] == ["a", "b"]
    assert [effect.id for effect in second] == ["c", "d"]
    assert await repo.list_pending(limit=2, after=second[-1]) == []


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_lease_repository_grants_exactly_one_live_holder_at_a_time(
    sessions: SessionFactory,
) -> None:
    """A rival holder is refused while the lease is live, but wins it once it lapses."""

    repo = SqlLeaseRepository(sessions)
    name = "ingestion_progress_bridge"  # seeded (already-expired) by migration 0017

    assert await repo.try_acquire(name, "holder-a", ttl_seconds=1000) is True
    assert await repo.try_acquire(name, "holder-b", ttl_seconds=1000) is False  # still held by a
    assert await repo.try_acquire(name, "holder-a", ttl_seconds=1000) is True  # a renews

    assert await repo.try_acquire(name, "holder-a", ttl_seconds=-1) is True  # a's lease lapses
    assert await repo.try_acquire(name, "holder-b", ttl_seconds=1000) is True  # b takes over
    assert await repo.try_acquire(name, "holder-a", ttl_seconds=1000) is False  # a is now the rival


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_lease_repository_creates_an_unseeded_lease_on_first_acquire(
    sessions: SessionFactory,
) -> None:
    """A lease name with no migration row, such as a per-connection sync lease, still works."""

    repo = SqlLeaseRepository(sessions)
    name = "connection-sync:acme:demo/demo-tickets"

    assert await repo.try_acquire(name, "holder-a", ttl_seconds=1000) is True
    assert await repo.try_acquire(name, "holder-b", ttl_seconds=1000) is False
    assert await repo.try_acquire(name, "holder-a", ttl_seconds=-1) is True
    assert await repo.try_acquire(name, "holder-b", ttl_seconds=1000) is True


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_lease_repository_release_frees_only_its_own_lease(
    sessions: SessionFactory,
) -> None:
    """A holder's release lets a rival in at once; a rival's release changes nothing."""

    repo = SqlLeaseRepository(sessions)
    name = "connection-sync:acme:demo/demo-tickets"

    assert await repo.try_acquire(name, "holder-a", ttl_seconds=1000) is True
    await repo.release(name, "holder-b")
    assert await repo.try_acquire(name, "holder-b", ttl_seconds=1000) is False
    await repo.release(name, "holder-a")
    assert await repo.try_acquire(name, "holder-b", ttl_seconds=1000) is True
    await repo.release("never-acquired", "holder-a")


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_lease_repository_ignores_a_skewed_local_clock(
    sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """try_acquire must anchor both the expiry check and the new expiry to
    the database's own clock, never this process's -- otherwise a contender
    whose local clock merely runs ahead of the actual holder's (or of the
    database server) could believe a still-live lease had already lapsed
    and steal it, letting two holders run at once.

    holder-a acquires on a real, unskewed clock. holder-b then contends
    with its local clock skewed far enough forward that -- were try_acquire
    comparing against it -- holder-a's lease would look expired even though
    no real time (and certainly not the lease's actual 1000s ttl) has
    passed. Patching ``harborrag_core.base.datetime`` (rather than
    ``utc_now`` itself) is deliberate: ``utc_now()`` resolves ``datetime``
    from its own module's globals at call time, so this reaches every
    caller of ``utc_now`` regardless of how they imported it -- exactly the
    shape a reintroduced ``now = utc_now()`` in this repository would take.
    """
    repo = SqlLeaseRepository(sessions)
    name = "ingestion_progress_bridge"  # seeded (already-expired) by migration 0017

    real_now = utc_now()
    assert await repo.try_acquire(name, "holder-a", ttl_seconds=1000) is True

    skewed_now = real_now + timedelta(seconds=2000)  # past holder-a's real 1000s ttl

    class _SkewedDatetime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            del cls, tz
            return skewed_now

    monkeypatch.setattr("harborrag_core.base.datetime", _SkewedDatetime)

    # If try_acquire compared expires_at against this skewed process clock
    # instead of the database's, holder-a's real, still-live lease would
    # look expired 2000s in -- long past its real 1000s ttl -- and
    # holder-b would wrongly win it.
    assert await repo.try_acquire(name, "holder-b", ttl_seconds=1000) is False


@pytest.mark.asyncio
@pytest.mark.whitebox
async def test_lease_repository_has_a_seeded_row_for_effect_recovery(
    sessions: SessionFactory,
) -> None:
    """Migration 0018 seeds the effect-recovery lease row as already lapsed."""

    repo = SqlLeaseRepository(sessions)
    name = "control_plane_effect_recovery"  # seeded (already-expired) by migration 0018

    assert await repo.try_acquire(name, "holder-a", ttl_seconds=1000) is True
