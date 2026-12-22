"""One recovery drain reaches the end of the queue, however many effects keep failing."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from harborrag_core.base import utc_now
from harborrag_core.domain.activity import ActivityEntry
from harborrag_core.domain.pending_effect import PendingControlPlaneEffect
from harborrag_core.testing.control_plane_fakes import (
    FakeActivityRepository,
    FakeLeaseRepository,
    FakePendingEffectRepository,
)
from harborrag_runtime.application.control_plane.effect_recovery import (
    EFFECT_RECOVERY_LEASE_NAME,
    EFFECT_RECOVERY_LEASE_TTL_SECONDS,
    recover_pending_control_plane_effects,
)

from .control_plane_fixtures import control_plane_app_service

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

QUEUED_AT = datetime(2026, 12, 1, tzinfo=UTC)
FULL_PAGE = 100


def _failing(name: str, *, created_at: datetime = QUEUED_AT) -> PendingControlPlaneEffect:
    return PendingControlPlaneEffect(name, "unknown_kind", {}, created_at=created_at)


def _audit(name: str, *, created_at: datetime) -> PendingControlPlaneEffect:
    return PendingControlPlaneEffect(
        name,
        "log_activity",
        {
            "id": f"act-{name}",
            "actor": "tester",
            "verb": "created",
            "entity_type": "connection",
            "entity_id": "docs",
            "summary": "Created connection 'Docs'",
            "tenant_id": "DEFAULT",
            "created_at": created_at.isoformat(),
        },
        created_at=created_at,
    )


def _queue(*effects: PendingControlPlaneEffect) -> FakePendingEffectRepository:
    return FakePendingEffectRepository({effect.id: effect for effect in effects})


async def test_a_full_page_of_failing_effects_does_not_hold_back_a_newer_one() -> None:
    """The newest effect runs although a whole page of older ones fails every time.

    Mutant killed: one page read per drain, which the failing effects fill for ever.
    """
    failing = [_failing(f"bad-{index:03}") for index in range(FULL_PAGE)]
    good = _audit("good", created_at=QUEUED_AT + timedelta(seconds=1))
    pending = _queue(*failing, good)
    activity = FakeActivityRepository()
    service = control_plane_app_service(activity_repository=activity, pending_effects=pending)

    recovered = await service.recover_pending_control_plane_effects()

    assert recovered == 1
    assert [entry.id for entry in activity.entries] == ["act-good"]
    assert set(pending.effects) == {effect.id for effect in failing}


@pytest.mark.parametrize("count", [3, 4, 5], ids=["part-page", "whole-pages", "one-over"])
async def test_each_effect_is_tried_once_per_drain(count: int) -> None:
    """Effects queued in the same instant are neither tried twice nor skipped between pages.

    Mutants killed: a cursor on the time alone, which skips the rest of a tie or repeats it;
    a cursor moved only past effects that succeeded, which reads the failing ones again.
    """
    pending = _queue(*(_failing(f"bad-{index}") for index in range(count)))
    tried: Counter[str] = Counter()

    async def fail(effect: PendingControlPlaneEffect) -> bool:
        tried[effect.id] += 1
        if tried[effect.id] > 1:
            pytest.fail(f"{effect.id} was tried twice in one drain")
        raise RuntimeError("store unavailable")

    recovered = await recover_pending_control_plane_effects(
        SimpleNamespace(pending_effects=pending), limit=2, erasure_handler=fail
    )

    assert recovered == 0
    assert tried == Counter(list(pending.effects))


async def test_effects_queued_during_a_drain_wait_for_the_next_one() -> None:
    """A replay that queues another effect every time cannot keep the drain running.

    Mutant killed: the drain running until the queue is empty.
    """
    pending = _queue(*(_failing(f"old-{index}") for index in range(3)))
    tried: list[str] = []

    async def replay_queues_another(effect: PendingControlPlaneEffect) -> bool:
        tried.append(effect.id)
        if len(tried) > FULL_PAGE:
            pytest.fail("the drain follows the effects it queues itself")
        await pending.enqueue(_failing(f"new-{len(tried)}", created_at=utc_now()))
        return True

    recovered = await recover_pending_control_plane_effects(
        SimpleNamespace(pending_effects=pending), limit=1, erasure_handler=replay_queues_another
    )

    assert recovered == 3
    assert tried == ["old-0", "old-1", "old-2"]
    assert set(pending.effects) == {"new-1", "new-2", "new-3"}


@dataclass(slots=True)
class _LeaseChangingActivity(FakeActivityRepository):
    """Sets the drain's lease each time an audit entry is appended.

    Args:
        leases: The lease store to change.
        holder: Holder to write; ``None`` keeps the current one.
        remaining: Lifetime left on the lease after the change.
    """

    leases: FakeLeaseRepository | None = None
    holder: str | None = None
    remaining: timedelta = timedelta(seconds=1)

    async def append(self, entry: ActivityEntry) -> None:
        await FakeActivityRepository.append(self, entry)
        assert self.leases is not None
        current, _ = self.leases.leases[EFFECT_RECOVERY_LEASE_NAME]
        self.leases.leases[EFFECT_RECOVERY_LEASE_NAME] = (
            self.holder or current,
            utc_now() + self.remaining,
        )


async def test_a_drain_that_loses_its_lease_stops_before_the_next_page() -> None:
    """Another process now drains the queue, so this one leaves it the remaining pages.

    Mutant killed: the lease taken only once, before the first page.
    """
    leases = FakeLeaseRepository()
    pending = _queue(
        *(_audit(f"e{index}", created_at=QUEUED_AT + timedelta(seconds=index)) for index in (1, 2))
    )
    activity = _LeaseChangingActivity(leases=leases, holder="other", remaining=timedelta(minutes=1))
    service = control_plane_app_service(
        activity_repository=activity, pending_effects=pending, leases=leases
    )

    recovered = await service.recover_pending_control_plane_effects(limit=1)

    assert recovered == 1
    assert set(pending.effects) == {"e2"}
    assert leases.leases[EFFECT_RECOVERY_LEASE_NAME][0] == "other"


async def test_the_lease_is_renewed_between_pages() -> None:
    """A long drain keeps the lease for its full lifetime from the last page it reads.

    Mutant killed: the lease only checked between pages and left to run out.
    """
    leases = FakeLeaseRepository()
    pending = _queue(_audit("e1", created_at=QUEUED_AT))
    service = control_plane_app_service(
        activity_repository=_LeaseChangingActivity(leases=leases),
        pending_effects=pending,
        leases=leases,
    )

    await service.recover_pending_control_plane_effects(limit=1)

    _, expires_at = leases.leases[EFFECT_RECOVERY_LEASE_NAME]
    assert expires_at - utc_now() > timedelta(seconds=EFFECT_RECOVERY_LEASE_TTL_SECONDS / 2)
