"""Nothing a caller got is served again to another caller, or to the same one after a revocation.

The real retrieval engine, knowledge facade and document context tool run over the canary
world: a real Qdrant and the corpus's permission store. Two callers of one tenant send the
same search to the same engine, and a document context cursor outlives a grant revocation.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from harborrag_core.contracts.tools import ToolInvocationContext
from harborrag_core.ingestion import ArtifactReference, ChunkIndexEntry, ChunkSetArtifacts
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
from harborrag_engine.retrieval.service.contracts import RuntimeRetrievalReport
from harborrag_engine.security import AccessRequest
from harborrag_engine.tools.dispatcher import ToolInvoker
from harborrag_engine.tools.reader_tools import GetDocumentContextTool
from harborrag_runtime.testing.acl_world import (
    CanaryArtifacts,
    CanarySearchWorld,
    canary_chunk_id,
    canary_search_world,
)

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
GET_DOCUMENT_CONTEXT = "get_document_context"
PAST_THE_ACCESS_CACHE = 61.0
"""Seconds that outlast the access service's 60-second cache of a caller's grants."""


def _canary_document(source_key: str) -> CanaryDocument:
    """Return the canary document of a corpus source."""
    return next(
        document
        for document in CANARY_CORPUS.documents
        if document.source_key == source_key and document.name == CANARY_DOCUMENT_NAME
    )


EMPLOYEES = _canary_document("employees")
EMPLOYEES_DOCUMENT_ID = str(canary_document_id(EMPLOYEES))
EMPLOYEES_ACTIVE_CHUNK_ID = canary_chunk_id(EMPLOYEES, EMPLOYEES.superseded_versions + 1)


@dataclass
class _Clock:
    """A monotonic clock that moves only when a test advances it.

    Attributes:
        now: The current reading, in seconds.
    """

    now: float = 1_000.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now


def _finds_employees(report: RuntimeRetrievalReport) -> bool:
    """Tell whether any result is the EMPLOYEES canary document or holds its token."""
    return any(
        result.metadata.get("document_id") == EMPLOYEES_DOCUMENT_ID
        or EMPLOYEES_CANARY in result.text
        for result in report.results
    )


async def test_hr_then_eng_same_query_shares_no_result(world: CanarySearchWorld) -> None:
    """``eng.user`` sending ``hr.user``'s query right after gets none of ``hr.user``'s EMPLOYEES results.

    Both callers are in the same tenant and send the same text to the same engine, so a
    cache keyed by query and tenant would answer the second search from the first.

    Mutant killed: any result cache keyed by query text and tenant, which serves
    ``hr.user``'s EMPLOYEES passages to ``eng.user``.
    """
    hr = await world.search("hr.user", EMPLOYEES_CANARY)
    eng = await world.search("eng.user", EMPLOYEES_CANARY)

    assert _finds_employees(hr)
    assert not _finds_employees(eng)
    assert EMPLOYEES_CANARY not in repr(eng.results)


def _with_continuation(
    monkeypatch: pytest.MonkeyPatch, artifacts: CanaryArtifacts, chunk_id: str
) -> None:
    """Index the version holding ``chunk_id`` as two chunks, so its first page has a next page.

    Every canary version holds one chunk, so a document context read of it never ends with a
    cursor. The second index entry sits right after the first and is served the same chunk.

    Args:
        monkeypatch: Replaces the double's ``get_artifacts`` until the test ends.
        artifacts: The world's artifacts double; every other version is served unchanged.
        chunk_id: The one chunk of the version to extend.
    """
    served = artifacts.get_artifacts

    async def get_artifacts(
        chunks: ArtifactReference,
        index: ArtifactReference,
        *,
        context: StorageOperationContext,
    ) -> ChunkSetArtifacts:
        """Return the stored artifacts, with a second entry when they hold ``chunk_id``."""
        stored = await served(chunks, index, context=context)
        (entry,) = stored.entries
        if entry.chunk_id != chunk_id:
            return stored
        size = stored.chunks.byte_size
        return ChunkSetArtifacts(
            chunks=stored.chunks.model_copy(update={"byte_size": 2 * size}),
            index=stored.index,
            entries=(
                entry,
                ChunkIndexEntry(
                    chunk_id=f"{chunk_id}_continued", byte_offset=size, byte_length=size
                ),
            ),
        )

    monkeypatch.setattr(artifacts, "get_artifacts", get_artifacts)


async def _reader_access(world: CanarySearchWorld, key_name: str) -> AccessContext:
    """Return the access a by-ID read of a corpus key runs with, as a transport builds it."""
    caller = await world.caller(key_name)
    return await world.access.check_request(caller, AccessRequest(Action.READ_DOCUMENT))


async def _document_context(
    tools: ToolInvoker, access: AccessContext, **arguments: object
) -> dict[str, object]:
    """Call the document context tool for the EMPLOYEES canary as the caller ``access`` names."""
    return await tools.invoke(
        GET_DOCUMENT_CONTEXT,
        {"tenant_id": TENANT_A, "document_id": EMPLOYEES_DOCUMENT_ID, **arguments},
        context=ToolInvocationContext(access=access),
    )


async def test_document_context_cursor_is_rechecked_after_revocation(
    qdrant_url: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Page 2 of an EMPLOYEES document through ``hr.user``'s cursor is unavailable once HR loses EMPLOYEES.

    ``hr.user`` reads page 1 through ``GetDocumentContextTool`` over ``world.knowledge`` and
    gets a cursor, which reads page 2 while the grant stands. Then the HR grant on EMPLOYEES is
    revoked and the clock passes the access cache, and the same cursor reads nothing.

    Mutant killed: a cursor treated as authorization, such as a continuation page that skips
    the access check its first page passed.
    """
    clock = _Clock()
    async with canary_search_world(qdrant_url=qdrant_url, monotonic=clock) as world:
        _with_continuation(monkeypatch, world.artifacts, EMPLOYEES_ACTIVE_CHUNK_ID)
        tools = ToolInvoker([GetDocumentContextTool(knowledge=world.knowledge)])
        page_1 = await _document_context(tools, await _reader_access(world, "hr.user"), limit=1)
        cursor = page_1["next_cursor"]
        assert isinstance(cursor, str)
        granted = await _document_context(
            tools, await _reader_access(world, "hr.user"), cursor=cursor
        )

        world.store.revoke_grant("HR", "employees")
        clock.now += PAST_THE_ACCESS_CACHE
        revoked = await _document_context(
            tools, await _reader_access(world, "hr.user"), cursor=cursor
        )

    assert (page_1["ok"], page_1["outcome"]) == (True, "ok")
    assert EMPLOYEES_CANARY in repr(page_1["chunks"])
    assert (granted["ok"], granted["outcome"]) == (True, "ok")
    assert EMPLOYEES_CANARY in repr(granted["chunks"])
    assert (revoked["ok"], revoked["outcome"]) == (True, "unavailable")
    assert revoked["chunks"] == []
    assert revoked["next_cursor"] is None
    assert EMPLOYEES_CANARY not in repr(revoked)
