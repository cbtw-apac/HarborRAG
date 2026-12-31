"""Document context windows stay bounded, anchored and bound to one version."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from harborrag_core.chunking import (
    ChunkHierarchy,
    ChunkKind,
    ChunkRecord,
    ChunkSecurity,
    ConnectorType,
    DocumentKind,
    RecordKind,
)
from harborrag_core.contracts.errors import HarborCapabilityError
from harborrag_core.contracts.reader import DocumentContextRequest
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import DocumentId, TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.access_rules import DocumentFacts
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.retrieval.service import document_context
from harborrag_engine.retrieval.service.document_context import DocumentContextReader
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.testing.retrieval_fakes import (
    FAKE_LABELS,
    SupersedingAccessStore,
    fake_access_store,
    fake_document,
)

pytestmark = pytest.mark.unit

ACCESS = AccessContext.system("tenant-1")
CONTEXT = StorageOperationContext.for_access(
    ACCESS, operation_kind="document-context", idempotency_key="request-1"
)
SECTIONS = (("Overview",), ("Details",), ("Details",))
OTHER_TENANT = SourceLabels("tenant-2", "prj_test", "src_test")
"""Labels that put ``document-1`` outside every scope of ``tenant-1``."""


@dataclass(frozen=True, slots=True)
class _Placement:
    """Where a record sits in its stored chunk set.

    Attributes:
        record_kind: Route or evidence.
        ordinal: Position among the records of the same kind.
        section_path: Section the record belongs to.
    """

    record_kind: RecordKind
    ordinal: int
    section_path: tuple[str, ...]


ROUTED_RECORDS = (
    _Placement(RecordKind.ROUTE, 0, ()),
    _Placement(RecordKind.ROUTE, 1, ("Overview",)),
    _Placement(RecordKind.EVIDENCE, 0, ("Overview",)),
    _Placement(RecordKind.ROUTE, 2, ("Details",)),
    _Placement(RecordKind.EVIDENCE, 1, ("Details",)),
    _Placement(RecordKind.EVIDENCE, 2, ("Details",)),
    _Placement(RecordKind.ROUTE, 3, ("Appendix",)),
)


def _chunk(
    index: int,
    content: str,
    tenant_id: str = "tenant-1",
    *,
    placement: _Placement | None = None,
) -> ChunkRecord:
    place = placement or _Placement(RecordKind.EVIDENCE, index, SECTIONS[index])
    return ChunkRecord(
        strategy_version="strategy-1",
        logical_chunk_id=f"logical-{index}",
        chunk_id=f"chunk-{index}",
        connector_type=ConnectorType.LOCAL,
        document_kind=DocumentKind.LOCAL_FILE,
        record_kind=place.record_kind,
        chunk_kind=ChunkKind.TEXT,
        tenant_id=tenant_id,
        connection_id="connection-1",
        source_scope_id="source-1",
        source_item_id="guide.md",
        source_version="source-version-1",
        document_id="document-1",
        document_version_id="version-1",
        ordinal=place.ordinal,
        content=content,
        embedding_text=content,
        search_text=content,
        token_count=3,
        content_hash=f"hash-{index}",
        hierarchy=ChunkHierarchy(document_title="Guide", section_path=place.section_path),
        security=ChunkSecurity(permission_set_id="public"),
    )


def _store_holding(facts: DocumentFacts) -> InMemoryAccessStore:
    """Return a permission store that holds only ``facts``."""
    store = InMemoryAccessStore()
    store.put_document(facts)
    return store


def _changing_store(change: DocumentFacts) -> SupersedingAccessStore:
    """Return a store holding ``document-1`` at ``version-1`` until its first lookup, then ``change``."""
    store = SupersedingAccessStore((change,))
    store.put_document(fake_document("document-1", "version-1"))
    return store


class Snapshots:
    """Serves ``versions`` in turn, repeating the last one, and counts its calls."""

    def __init__(self, *versions: str | None) -> None:
        self.versions = list(versions or ("version-1",))
        self.calls = 0

    async def active_snapshot(self, document_id):
        """Return the next version's snapshot of ``document-1``, or ``None`` for no version."""
        self.calls += 1
        version = self.versions.pop(0) if len(self.versions) > 1 else self.versions[0]
        if document_id != "document-1" or version is None:
            return None
        return SimpleNamespace(
            document_version_id=version,
            chunk_artifact=object(),
            chunk_index_artifact=object(),
        )


class Chunks:
    """Chunk artifact reader holding ``chunks`` in index order.

    Args:
        *chunks: The chunks of the version, in the order the index lists them.
    """

    def __init__(self, *chunks: ChunkRecord) -> None:
        self.values = {str(item.chunk_id): item for item in chunks}

    async def get_artifacts(self, chunks, index, *, context):
        """Return an index listing every chunk."""
        del chunks, index, context
        return SimpleNamespace(entries=tuple(SimpleNamespace(chunk_id=key) for key in self.values))

    async def get_chunk(self, artifacts, chunk_id, *, context):
        """Return the chunk ``chunk_id``."""
        del artifacts, context
        return self.values[chunk_id]


def _default_chunks() -> Chunks:
    return Chunks(_chunk(0, "First."), _chunk(1, "Second."), _chunk(2, "Third."))


def _routed_chunks() -> Chunks:
    """Store routes between evidence as ingestion does, each kind with its own ordinals.

    The last section holds only a route, so outlines and the last cursor are checked against it.
    """
    return Chunks(
        *(
            _chunk(index, f"Record {index}.", placement=placement)
            for index, placement in enumerate(ROUTED_RECORDS)
        )
    )


def _access(store: InMemoryAccessStore | None = None) -> AccessService:
    """Return an access service whose final check reads ``store``, else ``fake_access_store()``."""
    return AccessService(
        store if store is not None else fake_access_store(),
        AccessServiceOptions(environment="dev"),
    )


def _reader(
    chunks: Chunks | None = None,
    store: InMemoryAccessStore | None = None,
    snapshots: Snapshots | None = None,
) -> DocumentContextReader:
    resources = SimpleNamespace(
        access=_access(store),
        snapshots=snapshots if snapshots is not None else Snapshots(),
        chunks=chunks if chunks is not None else _default_chunks(),
        object_store_hosts=frozenset(),
        document_refs=None,
    )
    return DocumentContextReader(resources)  # type: ignore[arg-type]


async def _read(reader: DocumentContextReader, **options: object):
    request = DocumentContextRequest(ACCESS, "document-1", **options)  # type: ignore[arg-type]
    return await reader.read(request, "request-1", CONTEXT)


@pytest.mark.asyncio
async def test_a_reader_without_snapshots_is_not_configured() -> None:
    """A reader built without a snapshot reader refuses to read."""
    reader = DocumentContextReader(
        SimpleNamespace(
            access=_access(),
            snapshots=None,
            chunks=_default_chunks(),
            object_store_hosts=frozenset(),
            document_refs=None,
        )  # type: ignore[arg-type]
    )

    with pytest.raises(HarborCapabilityError, match="document context reader is not configured"):
        await _read(reader)


@pytest.mark.asyncio
async def test_a_window_reads_in_order_and_outlines_its_distinct_sections() -> None:
    """A window lists its chunks in order and outlines each section once."""
    response = await _read(_reader(), include_outline=True)

    assert response.outcome == "ok"
    assert response.document_version_id == "version-1"
    assert [item.chunk_id for item in response.chunks] == ["chunk-0", "chunk-1", "chunk-2"]
    assert response.outline == (("Overview",), ("Details",))
    assert response.next_offset is None
    assert response.document_title == "Guide"


@pytest.mark.asyncio
async def test_an_offset_past_the_end_reads_an_empty_window() -> None:
    """An offset past the last record reads an empty window with no title."""
    response = await _read(_reader(), offset=10)

    assert response.outcome == "ok"
    assert response.chunks == ()
    assert response.document_title is None


@pytest.mark.asyncio
async def test_a_chunk_anchor_starts_the_window_at_that_chunk() -> None:
    """A chunk anchor starts the window at that chunk."""
    response = await _read(_reader(), anchor_chunk_id="chunk-1", limit=1)

    assert [item.chunk_id for item in response.chunks] == ["chunk-1"]
    assert response.next_offset == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({}, ["chunk-2", "chunk-4", "chunk-5"], id="from-the-start"),
        pytest.param(
            {"anchor_chunk_id": "chunk-2"}, ["chunk-2", "chunk-4", "chunk-5"], id="evidence-anchor"
        ),
        pytest.param({"anchor_chunk_id": "chunk-3"}, ["chunk-4", "chunk-5"], id="route-anchor"),
        pytest.param({"anchor_section_path": ("Details",)}, ["chunk-4", "chunk-5"], id="section"),
    ],
)
async def test_a_window_returns_only_evidence_in_ordinal_order(
    options: dict[str, object], expected: list[str]
) -> None:
    """A window returns evidence only, in ordinal order, from wherever it starts."""
    response = await _read(_reader(chunks=_routed_chunks()), **options)

    assert [item.chunk_id for item in response.chunks] == expected
    assert {item.record_kind for item in response.chunks} == {RecordKind.EVIDENCE}
    ordinals = [item.ordinal for item in response.chunks]
    assert ordinals == sorted(set(ordinals))


@pytest.mark.asyncio
async def test_pages_count_evidence_and_end_without_a_cursor_before_a_trailing_route() -> None:
    """Pages count evidence only, and the last page has no cursor before a trailing route."""
    reader = _reader(chunks=_routed_chunks())
    pages: list[tuple[list[str], tuple[tuple[str, ...], ...]]] = []
    offset: int | None = 0
    while offset is not None and len(pages) < len(ROUTED_RECORDS):
        response = await _read(reader, offset=offset, limit=1, include_outline=True)
        pages.append(([item.chunk_id for item in response.chunks], response.outline))
        offset = response.next_offset

    assert pages == [
        (["chunk-2"], (("Overview",),)),
        (["chunk-4"], (("Details",),)),
        (["chunk-5"], (("Details",), ("Appendix",))),
    ]


@pytest.mark.asyncio
async def test_an_outline_keeps_a_section_that_holds_only_a_route() -> None:
    """The outline keeps a section that holds only a route."""
    response = await _read(_reader(chunks=_routed_chunks()), include_outline=True)

    assert response.outline == (("Overview",), ("Details",), ("Appendix",))
    assert response.next_offset is None


@pytest.mark.asyncio
async def test_a_section_anchor_starts_at_the_first_chunk_of_that_section() -> None:
    """A section anchor starts the window at the first chunk of that section."""
    response = await _read(_reader(), anchor_section_path=("Details",))

    assert [item.chunk_id for item in response.chunks] == ["chunk-1", "chunk-2"]
    assert all(item.section_path == ("Details",) for item in response.chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"anchor_chunk_id": "chunk-missing"},
        {"anchor_section_path": ("Appendix",)},
    ],
)
async def test_an_anchor_that_is_not_in_the_version_is_unavailable(
    options: dict[str, object],
) -> None:
    """An anchor the version does not hold makes the window unavailable."""
    response = await _read(_reader(), **options)

    assert response.outcome == "unavailable"
    assert response.chunks == ()
    assert response.document_version_id is None


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("store", "snapshots"),
    [
        pytest.param(
            _store_holding(fake_document("document-1", "version-1", labels=OTHER_TENANT)),
            Snapshots(),
            id="caller-may-not-read",
        ),
        pytest.param(InMemoryAccessStore(), Snapshots(), id="unknown-to-the-permission-store"),
        pytest.param(fake_access_store(), Snapshots(None), id="no-active-publication"),
        pytest.param(
            _changing_store(fake_document("document-1", "version-1", labels=OTHER_TENANT)),
            Snapshots(),
            id="access-revoked-mid-read",
        ),
        pytest.param(
            _changing_store(fake_document("document-1", "version-2")),
            Snapshots(),
            id="version-moves-mid-read",
        ),
        pytest.param(
            _changing_store(DocumentFacts(DocumentId("document-1"), FAKE_LABELS, None)),
            Snapshots(),
            id="unpublished-mid-read",
        ),
    ],
)
async def test_a_window_fails_closed_when_access_or_publication_does_not_hold(
    store: InMemoryAccessStore, snapshots: Snapshots
) -> None:
    """A window is unavailable unless the final check passes both before and after it.

    Mutants killed: both final checks skipped (``caller-may-not-read``,
    ``unknown-to-the-permission-store``); the one after the window skipped (the three
    mid-read cases).
    """
    response = await _read(_reader(store=store, snapshots=snapshots))

    assert response.outcome == "unavailable"
    assert response.chunks == ()


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_caller_without_a_scope_reads_nothing() -> None:
    """A caller without a scope gets ``unavailable`` before any snapshot or permission read.

    Mutant killed: the scope check removed, which reads the snapshot for a caller who may
    read nothing.
    """
    store = fake_access_store()
    snapshots = Snapshots()
    access = AccessContext(principal_id="user:usr_reader", tenant_id=TenantId("tenant-1"))
    request = DocumentContextRequest(access, "document-1")
    context = StorageOperationContext.for_access(access)

    response = await _reader(store=store, snapshots=snapshots).read(request, "request-1", context)

    assert response.outcome == "unavailable"
    assert snapshots.calls == 0
    assert store.calls["document_facts"] == 0


@pytest.mark.asyncio
async def test_a_chunk_from_another_tenant_makes_the_window_unavailable() -> None:
    """A chunk of another tenant in the version makes the whole window unavailable."""
    chunks = Chunks(_chunk(0, "First."), _chunk(1, "Leaked.", tenant_id="tenant-2"))

    response = await _read(_reader(chunks=chunks))

    assert response.outcome == "unavailable"
    assert response.chunks == ()


@pytest.mark.asyncio
async def test_the_content_budget_ends_a_window_before_the_overflowing_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The content budget ends a window before the chunk that would overflow it."""
    monkeypatch.setattr(document_context, "_CONTENT_BUDGET_BYTES", 10)

    response = await _read(_reader())

    assert [item.chunk_id for item in response.chunks] == ["chunk-0"]
    assert response.next_offset == 1
    assert response.outcome == "ok"


@pytest.mark.asyncio
async def test_a_single_chunk_over_budget_is_skipped_as_an_output_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first chunk over the budget is skipped and reported as an output limit."""
    monkeypatch.setattr(document_context, "_CONTENT_BUDGET_BYTES", 3)

    response = await _read(_reader())

    assert response.outcome == "output_limit"
    assert response.chunks == ()
    assert response.next_offset == 1
    assert response.document_title == "Guide"
