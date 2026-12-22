"""A read by ID answers an item outside the caller's grants exactly as a missing one.

The real evidence, document context and document metadata readers run over the canary
world: a real Qdrant, the corpus's permission store, and snapshot and chunk artifact doubles
that serve every corpus version to any caller. So the access final check is all that keeps
a document from a caller who may not read it. Each hidden read is paired with a granted read
of the same ID, which shows the doubles would have served it.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

import pytest

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.contracts.reader import (
    DocumentContextRequest,
    DocumentContextResponse,
    EvidenceReadItem,
    EvidenceReadRequest,
    EvidenceReadSelector,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.access_rules import Action
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    TENANT_A,
    CanaryDocument,
    canary_document_id,
)
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.security import AccessRequest
from harborrag_runtime.testing.acl_world import (
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_chunk_id,
)

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
ECHOED = "<echoed>"
"""Stands for the ID a response echoes, so a hidden and a missing answer compare equal."""
ARTIFACT_READS = ("get_artifacts", "get_chunk", "get_reference", "get_all")
"""Methods of the chunk artifact double that read chunk content."""


def _canary_document(source_key: str) -> CanaryDocument:
    """Return the canary document of a corpus source."""
    return next(
        document
        for document in CANARY_CORPUS.documents
        if document.source_key == source_key and document.name == CANARY_DOCUMENT_NAME
    )


EMPLOYEES = _canary_document("employees")
EMPLOYEES_ACTIVE_VERSION = EMPLOYEES.superseded_versions + 1


@dataclass(frozen=True)
class _Surface:
    """One read by ID: the ID of the active EMPLOYEES canary, the read, and its missing answer.

    Attributes:
        known_id: ID the read takes for the EMPLOYEES canary document's active version.
        read: Reads one ID as a caller and returns the answer with its echoed IDs replaced.
        missing: The answer to an ID that does not exist.
    """

    known_id: str
    read: Callable[[CanarySearchWorld, AccessContext, str], Awaitable[object]]
    missing: object


async def _read_evidence(world: CanarySearchWorld, access: AccessContext, chunk_id: str) -> object:
    """Read one chunk through the knowledge facade and return its item."""
    response = await world.knowledge.read_evidence(
        EvidenceReadRequest(access, (EvidenceReadSelector(chunk_id),))
    )
    (item,) = response.items
    return replace(item, chunk_id=ECHOED)


async def _read_document_context(
    world: CanarySearchWorld, access: AccessContext, document_id: str
) -> object:
    """Read the first window of a document through the knowledge facade."""
    response = await world.knowledge.get_document_context(
        DocumentContextRequest(access, document_id)
    )
    return replace(response, request_id=ECHOED, document_id=ECHOED)


async def _read_document_metadata(
    world: CanarySearchWorld, access: AccessContext, document_id: str
) -> object:
    """Read a document's metadata through the document catalog."""
    return await world.catalog.metadata(document_id, StorageOperationContext.for_access(access))


SURFACES = {
    "evidence": _Surface(
        canary_chunk_id(EMPLOYEES, EMPLOYEES_ACTIVE_VERSION),
        _read_evidence,
        EvidenceReadItem(ECHOED, "unavailable"),
    ),
    "document_context": _Surface(
        str(canary_document_id(EMPLOYEES)),
        _read_document_context,
        DocumentContextResponse(ECHOED, "unavailable", ECHOED),
    ),
    "document_metadata": _Surface(
        str(canary_document_id(EMPLOYEES)), _read_document_metadata, None
    ),
}


async def _reader_access(world: CanarySearchWorld, key_name: str) -> AccessContext:
    """Return the access a by-ID read of a corpus key runs with, as a transport builds it."""
    caller = await world.caller(key_name)
    return await world.access.check_request(caller, AccessRequest(Action.READ_DOCUMENT))


def _random_id() -> str:
    """Return an ID no corpus chunk or document has."""
    return f"random_{secrets.token_hex(8)}"


def _artifact_reads(world: CanarySearchWorld) -> int:
    """Return how many times the readers read chunk content from the artifact double."""
    return sum(world.artifacts.calls[name] for name in ARTIFACT_READS)


@pytest.mark.parametrize("surface", list(SURFACES))
async def test_by_id_out_of_grant_equals_missing(world: CanarySearchWorld, surface: str) -> None:
    """``eng.user`` reading the EMPLOYEES canary gets exactly the answer to an ID that does not exist.

    The final check runs before any chunk content is read, and ``hr.user``, who holds the
    EMPLOYEES grant, reads the same ID.

    Mutants killed: the final check skipped, which returns the EMPLOYEES text or metadata; a
    distinct ``"denied"`` availability or outcome; the check moved after the chunk read.
    """
    read = SURFACES[surface]
    eng = await _reader_access(world, "eng.user")

    hidden = await read.read(world, eng, read.known_id)
    missing = await read.read(world, eng, _random_id())

    assert hidden == missing == read.missing
    assert EMPLOYEES_CANARY not in repr(hidden)
    assert world.store.calls["document_facts"] >= 1
    assert _artifact_reads(world) == 0
    granted = await read.read(world, await _reader_access(world, "hr.user"), read.known_id)
    assert granted != read.missing


async def test_superseded_version_by_id_is_unavailable(world: CanarySearchWorld) -> None:
    """``hr.user`` reading version 1 of the EMPLOYEES canary gets it as unavailable, read from nothing.

    The final check drops the superseded point before its document's snapshot or artifacts
    are read; the active version 2 of the same document reads as available.

    Mutants killed: the final check skipped, or its version comparison removed, either of
    which reads the superseded point's document artifacts before anything checks the version.
    """
    hr = await _reader_access(world, "hr.user")
    superseded = canary_chunk_id(EMPLOYEES, 1)

    item = await _read_evidence(world, hr, superseded)

    assert item == EvidenceReadItem(ECHOED, "unavailable")
    assert STALE_EMPLOYEES_TOKEN not in repr(item)
    assert world.store.calls["document_facts"] >= 1
    assert sum(world.artifacts.calls.values()) == 0
    active = await _read_evidence(world, hr, canary_chunk_id(EMPLOYEES, EMPLOYEES_ACTIVE_VERSION))
    assert isinstance(active, EvidenceReadItem)
    assert active.availability == "available"
    assert EMPLOYEES_CANARY in str(active.text)


@pytest.mark.parametrize("surface", list(SURFACES))
@pytest.mark.parametrize("scope_kind", ["missing", "nothing"])
async def test_by_id_read_without_scope_is_unavailable_without_any_store_read(
    world: CanarySearchWorld, surface: str, scope_kind: str
) -> None:
    """A caller whose scope is missing or reaches nothing reads nothing from any store.

    ``missing`` has no scope at all; ``nothing`` is ``nogroup.user``, who holds no grant.

    Mutants killed: the scope check removed or moved after the first store read, which reads
    Qdrant, the snapshots or the permission store for a caller who may read nothing; a
    missing scope treated as the whole tenant, which reads the EMPLOYEES canary.
    """
    read = SURFACES[surface]
    access = (
        AccessContext(principal_id="user:usr_canary_noscope", tenant_id=TenantId(TENANT_A))
        if scope_kind == "missing"
        else await _reader_access(world, "nogroup.user")
    )

    answer = await read.read(world, access, read.known_id)

    assert answer == read.missing
    assert world.raw_calls == []
    assert world.store.calls["document_facts"] == 0
    assert sum(world.artifacts.calls.values()) == 0


def _read_target(read: _Surface, kind: str) -> tuple[str, str]:
    """Return the key that reads and the ID it reads, for a granted, hidden or missing ID.

    ``granted`` and ``hidden`` read the active EMPLOYEES canary, as ``hr.user`` and ``eng.user``.
    ``missing`` reads an ID that does not exist, as ``eng.user``.
    """
    match kind:
        case "granted":
            return "hr.user", read.known_id
        case "hidden":
            return "eng.user", read.known_id
        case _:
            return "eng.user", _random_id()


@pytest.mark.parametrize("surface", list(SURFACES))
async def test_by_id_hidden_and_missing_ids_each_read_the_store_once(
    world: CanarySearchWorld, surface: str
) -> None:
    """A hidden ID and a missing ID each cost exactly one permission-store lookup.

    Mutant killed: the store read only when the ID resolves, so a hidden ID costs one more
    lookup than a missing one, which tells a caller by latency that the hidden ID exists.
    """
    read = SURFACES[surface]
    eng = await _reader_access(world, "eng.user")
    lookups: list[int] = []

    for identifier in (read.known_id, _random_id()):
        before = world.store.calls["document_facts"]
        await read.read(world, eng, identifier)
        lookups.append(world.store.calls["document_facts"] - before)

    assert lookups == [1, 1]


@pytest.mark.parametrize("surface", list(SURFACES))
@pytest.mark.parametrize("kind", ["granted", "hidden", "missing"])
async def test_by_id_read_with_the_store_down_raises_unavailable(
    world: CanarySearchWorld, surface: str, kind: str
) -> None:
    """A permission store outage fails a read by ID, whether the ID is granted, hidden or missing.

    The caller's access is built first; only the read meets the outage. It makes its one store
    lookup and reads no chunk artifact, so the check comes before any content.

    Mutants killed: the error turned into a per-item ``"unavailable"``, which hides an outage
    as a missing item (``granted``, ``hidden``); a missing ID that skips the store, which then
    answers normally while an existing one fails, so an outage tells the two apart
    (``missing``).
    """
    read = SURFACES[surface]
    key_name, identifier = _read_target(read, kind)
    access = await _reader_access(world, key_name)
    world.store.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await read.read(world, access, identifier)

    assert world.store.calls["document_facts"] == 1
    assert _artifact_reads(world) == 0


async def test_document_context_version_changed_is_only_reported_after_the_check(
    world: CanarySearchWorld,
) -> None:
    """A wrong expected version of an ungranted document is unavailable, not version_changed.

    ``hr.user``, who holds the grant, gets ``version_changed`` for the same request.

    Mutant killed: the version comparison placed before the check, which tells a caller that
    an ungranted document exists and names its active version.
    """
    document_id = str(canary_document_id(EMPLOYEES))
    request = DocumentContextRequest(
        await _reader_access(world, "eng.user"),
        document_id,
        expected_document_version_id="ver_canary_wrong",
    )

    hidden = await world.knowledge.get_document_context(request)
    granted = await world.knowledge.get_document_context(
        replace(request, access=await _reader_access(world, "hr.user"))
    )

    assert replace(hidden, request_id=ECHOED) == DocumentContextResponse(
        ECHOED, "unavailable", document_id
    )
    assert granted.outcome == "version_changed"
