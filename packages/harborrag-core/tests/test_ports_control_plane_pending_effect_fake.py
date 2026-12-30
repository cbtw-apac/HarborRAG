"""Contract test for FakePendingEffectRepository.

Split out of test_ports_control_plane_fakes.py (file-length gate).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from harborrag_core.domain.pending_effect import PendingControlPlaneEffect
from harborrag_core.testing.control_plane_fakes import FakePendingEffectRepository

pytestmark = pytest.mark.whitebox


@pytest.mark.asyncio
async def test_fake_pending_effect_repository_is_oldest_first_and_completion_removes_it() -> None:
    repository = FakePendingEffectRepository()
    first = PendingControlPlaneEffect(id="eff-1", kind="retire_secret", payload={"ref": "s1"})
    second = PendingControlPlaneEffect(id="eff-2", kind="log_activity", payload={"id": "act-1"})
    await repository.enqueue(first)
    await repository.enqueue(second)

    assert [effect.id for effect in await repository.list_pending()] == ["eff-1", "eff-2"]
    assert [effect.id for effect in await repository.list_pending(limit=1)] == ["eff-1"]

    await repository.complete("eff-1")
    assert [effect.id for effect in await repository.list_pending()] == ["eff-2"]
    await repository.complete("eff-1")  # already gone: a no-op, not an error
    assert [effect.id for effect in await repository.list_pending()] == ["eff-2"]


@pytest.mark.asyncio
async def test_fake_pending_effects_continue_after_the_last_one_of_a_tie() -> None:
    """The fake pages as the SQL queue does, also from an effect already completed.

    Mutant killed: the cursor compared by time alone, which skips the rest of a tie.
    """
    queued_at = datetime(2026, 12, 1, tzinfo=UTC)
    effects = [
        PendingControlPlaneEffect(name, "retire_secret", {}, created_at=queued_at)
        for name in ("a", "b", "c")
    ]
    repository = FakePendingEffectRepository({effect.id: effect for effect in effects})

    first = await repository.list_pending(limit=2)
    await repository.complete("b")
    second = await repository.list_pending(limit=2, after=first[-1])

    assert [effect.id for effect in first] == ["a", "b"]
    assert [effect.id for effect in second] == ["c"]
    assert await repository.list_pending(after=second[-1]) == []
