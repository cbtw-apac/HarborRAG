"""A read by ID outside the caller's grants is the caller's not-found, never a drift drop."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from harborrag_core.contracts.reader import EvidenceReadRequest, EvidenceReadSelector
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security import AccessContext
from harborrag_core.security.access_rules import Action
from harborrag_core.security.canary_corpus import CANARY_CORPUS, CANARY_DOCUMENT_NAME, TENANT_A
from harborrag_engine.security import (
    AccessRequest,
    ContextCache,
    DecisionRecord,
    Transport,
    access_decision,
)
from harborrag_runtime.testing.acl_world import CanarySearchWorld, canary_chunk_id

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

EMPLOYEES = next(
    document
    for document in CANARY_CORPUS.documents
    if document.source_key == "employees" and document.name == CANARY_DOCUMENT_NAME
)
EMPLOYEES_CANARY_CHUNK = canary_chunk_id(EMPLOYEES, EMPLOYEES.superseded_versions + 1)
"""The chunk of the EMPLOYEES canary document's active version."""


@dataclass
class RecordingAccessTelemetry:
    """Access telemetry that keeps every decision record.

    Attributes:
        records: Decision records, in the order they were emitted.
    """

    records: list[DecisionRecord] = field(default_factory=list)

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Ignore the key."""
        del key_id

    def record_decision(self, record: DecisionRecord) -> None:
        """Keep the record."""
        self.records.append(record)

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Ignore the lookup."""
        del cache, seconds


async def _reader_access(world: CanarySearchWorld, key_name: str) -> AccessContext:
    """Check a by-ID read of a corpus key, as a transport does."""
    caller = await world.caller(key_name)
    return await world.access.check_request(caller, AccessRequest(Action.READ_DOCUMENT))


async def _availability(world: CanarySearchWorld, access: AccessContext) -> list[str]:
    """Read the EMPLOYEES canary chunk through the knowledge facade and return its availability."""
    response = await world.knowledge.read_evidence(
        EvidenceReadRequest(access, (EvidenceReadSelector(EMPLOYEES_CANARY_CHUNK),))
    )
    return [item.availability for item in response.items]


async def test_by_id_out_of_grant_read_is_not_a_drop(world: CanarySearchWorld) -> None:
    """Kills: drops counted inside ``AccessService.final_check``.

    Any caller could then page on-call by asking for a foreign chunk ID, because only a
    search's drops may feed the drift counts. ``hr.user``, who holds the EMPLOYEES grant, reads
    the same chunk, so the final check dropped a real document rather than an unknown ID.
    """
    assert await _availability(world, await _reader_access(world, "hr.user")) == ["available"]
    telemetry = RecordingAccessTelemetry()

    async with access_decision(telemetry, transport=Transport.SDK, operation="read_evidence"):
        hidden = await _availability(world, await _reader_access(world, "eng.user"))

    assert hidden == ["unavailable"]
    [record] = telemetry.records
    assert record.key_id == world.store.key_id("eng.user")
    assert record.tenant_id == TENANT_A
    assert record.dropped == {}
    assert (record.candidates_before_count, record.candidates_after_count) == (0, 0)
    assert world.drops == []
