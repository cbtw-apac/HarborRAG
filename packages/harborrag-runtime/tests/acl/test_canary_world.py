"""The canary world stores evidence as production does, so reader tests on it read real points."""

from __future__ import annotations

from uuid import UUID

import pytest

from harborrag_core.contracts.reader import EvidenceReadRequest, EvidenceReadSelector
from harborrag_core.ingestion import DocumentIdentityBuilder
from harborrag_core.security.access_rules import Action
from harborrag_engine.security import AccessRequest
from harborrag_runtime.testing.acl_world import CanarySearchWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]


async def test_a_searched_chunk_is_read_by_the_point_id_production_derives(
    world: CanarySearchWorld,
) -> None:
    """A chunk a search returned is read again by ID through the real evidence reader.

    ``ImmutableEvidenceReader`` looks the point up by the ID that
    ``DocumentIdentityBuilder.point_id`` derives from the chunk ID, then reads the chunk from
    the world's artifacts. The by-ID read shows in ``raw_calls`` like every other point read.

    Mutants killed: points stored under the chunk ID instead of production's point ID, which
    every by-ID reader misses; and by-ID reads left out of ``raw_calls``.
    """
    caller = await world.caller("eng.user")
    access = await world.access.check_request(caller, AccessRequest(Action.READ_DOCUMENT))
    report = await world.search("eng.user", "CANARY-TECH")
    chunk_id = next(result.id for result in report.results if "CANARY-TECH" in result.text)
    point_id = DocumentIdentityBuilder().point_id(chunk_id=chunk_id)

    response = await world.knowledge.read_evidence(
        EvidenceReadRequest(access, (EvidenceReadSelector(chunk_id),))
    )

    (item,) = response.items
    assert (item.chunk_id, item.availability) == (chunk_id, "available")
    assert "CANARY-TECH" in str(item.text)
    assert world.raw_calls[-1]["ids"] == [UUID(point_id)]


def _recorded(world: CanarySearchWorld) -> dict[str, int]:
    """Return how many calls each recorder of the world holds."""
    return {
        "raw_calls": len(world.raw_calls),
        "drops": len(world.drops),
        "embed_requests": len(world.embed_requests),
        "artifact_calls": sum(world.artifacts.calls.values()),
        "store_calls": sum(world.store.calls.values()),
    }


async def test_reset_recorders_empties_every_recorder_of_the_world(
    world: CanarySearchWorld,
) -> None:
    """After a search and a read by ID, ``reset_recorders`` leaves no recorded call anywhere.

    A world that a module's tests share is reset before each test, so a test that counts
    calls sees only its own. Mutant killed: a reset that leaves the artifacts' or the
    permission store's call counts behind.
    """
    caller = await world.caller("eng.user")
    access = await world.access.check_request(caller, AccessRequest(Action.READ_DOCUMENT))
    report = await world.search("eng.user", "CANARY-TECH")
    await world.knowledge.read_evidence(
        EvidenceReadRequest(access, (EvidenceReadSelector(report.results[0].id),))
    )
    before = _recorded(world)

    world.reset_recorders()

    assert all(before.values()), before
    assert _recorded(world) == dict.fromkeys(before, 0)
