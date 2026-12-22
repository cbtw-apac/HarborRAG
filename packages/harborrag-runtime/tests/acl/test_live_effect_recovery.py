"""The effect-recovery drain reads the whole queue and keeps its lease on PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.jobs import SqlActivityRepository
from harborrag_adapters.repositories.database.control_plane.leases import SqlLeaseRepository
from harborrag_adapters.repositories.database.control_plane.pending_effects import (
    SqlPendingEffectRepository,
)
from harborrag_core.domain.pending_effect import PendingControlPlaneEffect
from harborrag_runtime.application.control_plane.effect_recovery import (
    EFFECT_RECOVERY_LEASE_NAME,
    EFFECT_RECOVERY_LEASE_TTL_SECONDS,
    recover_pending_control_plane_effects,
)

pytestmark = [pytest.mark.integration, pytest.mark.acl, pytest.mark.asyncio]

QUEUED_AT = datetime(2026, 12, 1, 8, 0, 0, 250_001, tzinfo=UTC)
FAILING = 100


@pytest.mark.xdist_group("acl_postgres")
async def test_a_newer_effect_runs_behind_a_full_page_of_failing_ones(
    acl_postgres_url: sa.URL,
) -> None:
    """The failing effects share one timestamp to the microsecond, so only the ID orders them.

    Mutants killed: one page read per drain; a cursor whose timestamp loses precision on the
    way to PostgreSQL and back, which reads the same page again.
    """
    engine = create_control_plane_engine(
        acl_postgres_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    sessions = create_session_factory(engine)
    pending = SqlPendingEffectRepository(sessions)
    activity = SqlActivityRepository(sessions)
    leases = SqlLeaseRepository(sessions)
    tried: list[str] = []

    async def still_leader() -> bool:
        return await leases.try_acquire(
            EFFECT_RECOVERY_LEASE_NAME, "process-a", ttl_seconds=EFFECT_RECOVERY_LEASE_TTL_SECONDS
        )

    async def note_attempt(effect: PendingControlPlaneEffect) -> bool:
        tried.append(effect.id)
        return False

    good = QUEUED_AT + timedelta(microseconds=1)
    try:
        for index in range(FAILING):
            await pending.enqueue(
                PendingControlPlaneEffect(
                    f"bad-{index:03}", "unknown_kind", {}, created_at=QUEUED_AT
                )
            )
        await pending.enqueue(
            PendingControlPlaneEffect(
                "good",
                "log_activity",
                {
                    "id": "act-good",
                    "actor": "tester",
                    "verb": "created",
                    "entity_type": "connection",
                    "entity_id": "docs",
                    "summary": "Created connection 'Docs'",
                    "tenant_id": "acme",
                    "created_at": good.isoformat(),
                },
                created_at=good,
            )
        )

        recovered = await recover_pending_control_plane_effects(
            SimpleNamespace(pending_effects=pending, activity=activity),
            limit=FAILING // 2,
            still_leader=still_leader,
            erasure_handler=note_attempt,
        )

        entries = await activity.list(tenant_ids=frozenset({"acme"}))
        left = await pending.list_pending(limit=FAILING + 1)
        taken_over = await leases.try_acquire(
            EFFECT_RECOVERY_LEASE_NAME, "process-b", ttl_seconds=EFFECT_RECOVERY_LEASE_TTL_SECONDS
        )
    finally:
        await engine.dispose()

    assert recovered == 1
    assert [entry.id for entry in entries] == ["act-good"]
    assert tried == [*(f"bad-{index:03}" for index in range(FAILING)), "good"]
    assert [effect.id for effect in left] == tried[:-1]
    assert not taken_over
