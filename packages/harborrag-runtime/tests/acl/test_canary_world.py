"""The canary world stores evidence as production does, so reader tests on it read real points."""

from __future__ import annotations

from uuid import UUID

import pytest

from harborrag_core.ingestion import DocumentIdentityBuilder
from harborrag_core.security.access_rules import Action
from harborrag_core.security.canary_corpus import CBTW
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import EVIDENCE_INDEX
from harborrag_engine.security import AccessRequest
from harborrag_runtime.testing.acl_world import CanarySearchWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]


async def test_a_searched_chunk_is_read_by_the_point_id_production_derives(
    world: CanarySearchWorld,
) -> None:
    """A chunk a search returned is found again by ID, as the evidence reader looks it up.

    ``ImmutableEvidenceReader`` reads ``get_records`` on the point ID that
    ``DocumentIdentityBuilder.point_id`` derives from the chunk ID, then checks the record's
    tenant and ``chunk_id``. The by-ID read shows in ``raw_calls`` like every other point read.

    Mutants killed: points stored under the chunk ID instead of production's point ID, which
    every by-ID reader misses; and by-ID reads left out of ``raw_calls``.
    """
    caller = await world.caller("eng.user")
    access = await world.access.check_request(caller, AccessRequest(Action.SEARCH))
    report = await world.search("eng.user", "CANARY-TECH")
    chunk_id = next(result.id for result in report.results if "CANARY-TECH" in result.text)
    point_id = DocumentIdentityBuilder().point_id(chunk_id=chunk_id)

    records = await world.retrieval.vector_repository.get_records(
        EVIDENCE_INDEX, (point_id,), context=StorageOperationContext.for_access(access)
    )

    assert [
        (record.id, str(record.tenant_id), record.payload["chunk_id"]) for record in records
    ] == [(point_id, CBTW, chunk_id)]
    assert world.raw_calls[-1]["ids"] == [UUID(point_id)]
