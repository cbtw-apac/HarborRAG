"""Document references: fixed keys, payload-first values, one batched back-fill."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping
from types import SimpleNamespace

import pytest

from harborrag_core.domain.document_ref import (
    DOCUMENT_REF_KEYS,
    DocumentIdentity,
    draft_from_chunk,
    draft_from_payload,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId, ProjectId, TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.access_rules import DocumentFacts
from harborrag_core.security.context import AccessScope, ScopeCoverage
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.retrieval.service import document_refs
from harborrag_engine.retrieval.service.document_refs import DocumentRefResolver
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.tools.document_ref_schema import DOCUMENT_REF_SCHEMA

pytestmark = pytest.mark.unit

TENANT = TenantId("tenant_a")


def _context(scope: AccessScope | None) -> StorageOperationContext:
    """Return the storage context of a reader who may read ``scope``."""
    return StorageOperationContext.for_access(
        AccessContext(principal_id="reader", tenant_id=TENANT, scope=scope),
        operation_kind="retrieval",
        idempotency_key="request-1",
    )


CONTEXT = _context(
    AccessScope(
        tenant_id=TENANT,
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset({ProjectId("prj_open")}),
    )
)
"""A reader of the ``prj_open`` project only."""


class _Store(InMemoryAccessStore):
    """Access store that records the documents of each lookup."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[frozenset[str]] = []

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        """Record ``document_ids``, then answer as the store does."""
        self.asked.append(frozenset(document_ids))
        return await super().document_facts(document_ids)


def _store() -> _Store:
    """Return a store with ``doc_1`` in the reader's project and ``doc_hidden`` in another."""
    store = _Store()
    for document_id, project_id in (("doc_1", "prj_open"), ("doc_hidden", "prj_other")):
        store.put_document(
            DocumentFacts(
                DocumentId(document_id),
                SourceLabels(TENANT, project_id, "src_1"),
                DocumentVersionId(f"dv_{document_id}"),
            )
        )
    return store


def _access(store: InMemoryAccessStore | None = None) -> AccessService:
    """Return an access service over ``store``, else over ``_store()``."""
    return AccessService(
        store if store is not None else _store(), AccessServiceOptions(environment="dev")
    )


class _Lookup:
    def __init__(self, identities: dict[str, DocumentIdentity]) -> None:
        self.identities = identities
        self.calls: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    async def document_identities(self, tenant_id, document_ids, parent_source_keys=()):
        self.calls.append((tenant_id, tuple(document_ids), tuple(parent_source_keys)))
        return {k: v for k, v in self.identities.items() if k in document_ids}


def _payload(index: int, **extra: object) -> dict[str, object]:
    return {
        "document_id": f"doc_{index}",
        "document_version_id": f"dv_{index}",
        "document_title": f"Title {index}",
        "connector_type": "jira",
        "source_scope_id": "scope_cpm",
        "source_item_id": f"CPM-{index}",
        **extra,
    }


def _identity(index: int, **extra: object) -> DocumentIdentity:
    return DocumentIdentity(
        document_id=f"doc_{index}",
        connector_type="jira",
        connection_id="conn_1",
        source_scope_id="scope_cpm",
        source_item_id=f"CPM-{index}",
        **extra,
    )


def test_serialized_reference_has_every_key_with_nulls() -> None:
    ref = draft_from_payload(_payload(1)).ref.to_dict()
    assert tuple(ref) == DOCUMENT_REF_KEYS
    assert ref["url"] is None
    assert ref["page"] is None
    assert set(ref) == set(DOCUMENT_REF_SCHEMA["required"])  # type: ignore[arg-type]


SIGNED_PAGE = "https://example.sharepoint.com/sites/a/Doc.aspx?sourcedoc=%7B1%7D&token=secret#x"
SAFE_PAGE = "https://example.sharepoint.com/sites/a/Doc.aspx?sourcedoc=%7B1%7D"


def _chunk(web_url: object, uri: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        document_id="doc_1",
        document_version_id="dv_1",
        document_kind=SimpleNamespace(value="sharepoint_file"),
        hierarchy=SimpleNamespace(document_title="Title 1", section_path=()),
        metadata={"web_url": web_url},
        source_item_id="item_1",
        connector_type=SimpleNamespace(value="sharepoint"),
        connection_id="conn_1",
        source_scope_id="scope_1",
        citation_locator=SimpleNamespace(page_start=None, uri=uri),
    )


@pytest.mark.parametrize(
    ("web_url", "expected"),
    [
        (SIGNED_PAGE, SAFE_PAGE),
        ("https://u:p@example.sharepoint.com/x", None),
        ("file:///srv/secret.docx", None),
        ("s3://artifacts/k", None),
    ],
)
def test_url_is_sanitized_by_both_constructors(web_url: str, expected: str | None) -> None:
    from_payload = draft_from_payload(_payload(1, web_url=web_url)).ref.url
    from_chunk = draft_from_chunk(_chunk(web_url)).ref.url
    assert from_payload == from_chunk == expected


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        (SIGNED_PAGE, SAFE_PAGE),
        ("https://u:p@example.atlassian.net/browse/ABC-1", None),
        ("file:///srv/repo/README.md", None),
    ],
)
def test_url_falls_back_to_the_sanitized_locator_uri(uri: str, expected: str | None) -> None:
    """Non-SharePoint sources carry their link only in the citation locator."""
    from_payload = draft_from_payload(_payload(1, citation_locator={"uri": uri})).ref.url
    from_chunk = draft_from_chunk(_chunk(None, uri=uri)).ref.url
    assert from_payload == from_chunk == expected


@pytest.mark.parametrize("link", ["web_url", "locator"])
def test_a_link_into_the_object_store_is_never_shown(link: str) -> None:
    """An ``https`` page of the artifact store is refused by both constructors.

    Mutant killed: ``storage_hosts`` not passed on to the link check, so a reference shows
    where a source file is stored.
    """
    stored = "https://rustfs.example.com/artifacts/raw/1"
    hosts = frozenset({"rustfs.example.com"})
    in_payload = {"web_url": stored} if link == "web_url" else {"citation_locator": {"uri": stored}}
    chunk = _chunk(stored) if link == "web_url" else _chunk(None, uri=stored)

    assert draft_from_payload(_payload(1, **in_payload), storage_hosts=hosts).ref.url is None
    assert draft_from_chunk(chunk, storage_hosts=hosts).ref.url is None


def test_a_chunks_web_url_wins_over_its_locator_uri() -> None:
    """Both links are safe here, so only their order decides."""
    chunk = _chunk(SAFE_PAGE, uri="https://graph.example/items/1")
    assert draft_from_chunk(chunk).ref.url == SAFE_PAGE


@pytest.mark.asyncio
async def test_legacy_payloads_are_backfilled_with_one_lookup() -> None:
    lookup = _Lookup({f"doc_{i}": _identity(i) for i in range(20)})
    drafts = [draft_from_payload(_payload(i)) for i in range(20)]
    refs = await DocumentRefResolver(lookup).resolve(CONTEXT, drafts)
    assert len(lookup.calls) == 1
    assert lookup.calls[0][0] == "tenant_a"
    assert all(ref.connection_id == "conn_1" for ref in refs)


@pytest.mark.asyncio
async def test_attachment_parent_is_resolved_in_the_same_lookup() -> None:
    lookup = _Lookup({"doc_2": _identity(2, source_item_to_document={"CPM-1": "doc_1"})})
    draft = draft_from_payload(
        _payload(2, document_kind="attachment", parent_source_item_id="CPM-1")
    )
    resolver = DocumentRefResolver(lookup, _access())
    [ref] = await resolver.resolve(CONTEXT, [draft])
    assert ref.parent_document_id == "doc_1"
    assert len(lookup.calls) == 1


@pytest.mark.asyncio
async def test_complete_payload_needs_no_lookup_and_payload_wins() -> None:
    lookup = _Lookup({"doc_1": _identity(1)})
    payload = _payload(1, document_kind="jira_issue", connection_id="conn_payload")
    [ref] = await DocumentRefResolver(lookup).resolve(CONTEXT, [draft_from_payload(payload)])
    assert lookup.calls == []
    assert ref.connection_id == "conn_payload"


@pytest.mark.asyncio
async def test_other_tenants_document_stays_unfilled() -> None:
    lookup = _Lookup({})  # the tenant-scoped query returns nothing for foreign ids
    [ref] = await DocumentRefResolver(lookup).resolve(CONTEXT, [draft_from_payload(_payload(9))])
    assert ref.connection_id is None


@pytest.mark.asyncio
async def test_failed_lookup_degrades_to_nulls() -> None:
    class _Broken:
        async def document_identities(self, *args, **kwargs):
            raise RuntimeError("db down")

    [ref] = await DocumentRefResolver(_Broken()).resolve(CONTEXT, [draft_from_payload(_payload(1))])
    assert ref.document_id == "doc_1"
    assert ref.connection_id is None


def _attachment(index: int, parent_key: str):
    return draft_from_payload(
        _payload(index, document_kind="attachment", parent_source_item_id=parent_key)
    )


@pytest.mark.acl
@pytest.mark.asyncio
async def test_only_parents_the_caller_may_read_are_shown_with_one_check() -> None:
    """A parent in another project is withheld, and all parents take one lookup.

    Mutants killed: the scope left out of the parent check, which names a document of a
    project the caller cannot read; one lookup per attachment.
    """
    parents = {"CPM-1": "doc_1", "CPM-9": "doc_hidden"}
    lookup = _Lookup({f"doc_{i}": _identity(i, source_item_to_document=parents) for i in (2, 3, 4)})
    store = _store()
    resolver = DocumentRefResolver(lookup, _access(store))
    drafts = [_attachment(2, "CPM-1"), _attachment(3, "CPM-9"), _attachment(4, "CPM-1")]

    refs = await resolver.resolve(CONTEXT, drafts)

    assert [ref.parent_document_id for ref in refs] == ["doc_1", None, "doc_1"]
    assert refs[1].document_id == "doc_3"
    assert refs[1].connection_id == "conn_1"
    assert store.asked == [frozenset({"doc_1", "doc_hidden"})]


def _failing_access() -> AccessService:
    """Return an access service whose store cannot be read."""
    store = _store()
    store.fail = True
    return _access(store)


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("access", "context"),
    [
        pytest.param(None, CONTEXT, id="no-service"),
        pytest.param(_failing_access(), CONTEXT, id="store-down"),
        pytest.param(_access(), _context(None), id="no-scope"),
    ],
)
async def test_a_parent_that_cannot_be_checked_is_withheld(
    access: AccessService | None, context: StorageOperationContext
) -> None:
    """Without an answer about the parent, only the attachment's own identity is shown.

    Mutant killed: a missing scope or an outage read as "may read everything".
    """
    lookup = _Lookup({"doc_2": _identity(2, source_item_to_document={"CPM-1": "doc_1"})})
    [ref] = await DocumentRefResolver(lookup, access).resolve(context, [_attachment(2, "CPM-1")])
    assert ref.parent_document_id is None
    assert ref.connection_id == "conn_1"


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_retired_parent_in_the_callers_scope_is_still_shown() -> None:
    """An attachment can stay active after its page was retired, so its link must survive.

    Mutant killed: ``readable_documents`` used for the parent check, which also needs an
    ACTIVE version.
    """
    store = _store()
    labels = SourceLabels(TENANT, "prj_open", "src_1")
    store.put_document(DocumentFacts(DocumentId("doc_1"), labels, None))
    lookup = _Lookup({"doc_2": _identity(2, source_item_to_document={"CPM-1": "doc_1"})})

    [ref] = await DocumentRefResolver(lookup, _access(store)).resolve(
        CONTEXT, [_attachment(2, "CPM-1")]
    )

    assert ref.parent_document_id == "doc_1"


PARENT_PAGE = "https://example.atlassian.net/wiki/spaces/ENG/pages/1"


def _linked_attachment(index: int, parent_key: str):
    locator = {"uri": f"{PARENT_PAGE}#attachment-{index}"}
    return draft_from_payload(
        _payload(
            index,
            document_kind="attachment",
            parent_source_item_id=parent_key,
            citation_locator=locator,
        )
    )


@pytest.mark.asyncio
async def test_an_attachment_keeps_the_parent_link_only_when_the_parent_is_readable() -> None:
    parents = {"ALPHA-1": "doc_1", "ALPHA-9": "doc_hidden"}
    lookup = _Lookup({f"doc_{i}": _identity(i, source_item_to_document=parents) for i in (2, 3)})
    resolver = DocumentRefResolver(lookup, _access())

    shown, hidden = await resolver.resolve(
        CONTEXT, [_linked_attachment(2, "ALPHA-1"), _linked_attachment(3, "ALPHA-9")]
    )

    assert (shown.parent_document_id, shown.url) == ("doc_1", PARENT_PAGE)
    assert (hidden.parent_document_id, hidden.url) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup",
    [None, _Lookup({}), _Lookup({"doc_2": _identity(2)})],
    ids=["no-lookup", "unknown-document", "parent-not-indexed"],
)
async def test_an_attachment_whose_parent_is_unresolved_has_no_link(lookup) -> None:
    resolver = DocumentRefResolver(lookup, _access())
    [ref] = await resolver.resolve(CONTEXT, [_linked_attachment(2, "ALPHA-1")])
    assert (ref.parent_document_id, ref.url) == (None, None)


@pytest.mark.asyncio
async def test_a_document_without_a_parent_keeps_its_link() -> None:
    draft = draft_from_payload(_payload(1, citation_locator={"uri": PARENT_PAGE}))
    [ref] = await DocumentRefResolver(None).resolve(CONTEXT, [draft])
    assert ref.url == PARENT_PAGE


@pytest.mark.parametrize(
    ("metadata", "source_key", "updated_at"),
    [
        (
            {"issue_key": " ", "updated_at": " ", "source_updated_at": "2026-01-02"},
            "item_1",
            "2026-01-02",
        ),
        (
            {"issue_key": "CPM-1", "updated_at": "2026-03-04", "source_updated_at": "2026-01-02"},
            "CPM-1",
            "2026-03-04",
        ),
        ({"updated_at": " ", "source_updated_at": ""}, "item_1", None),
    ],
)
def test_blank_chunk_metadata_falls_back(metadata, source_key, updated_at) -> None:
    chunk = _chunk(None)
    chunk.metadata = metadata
    ref = draft_from_chunk(chunk).ref
    assert (ref.source_key, ref.updated_at) == (source_key, updated_at)


def test_a_blank_payload_issue_key_falls_back_to_the_source_item() -> None:
    assert draft_from_payload(_payload(1, issue_key=" ")).ref.source_key == "CPM-1"


class _Stalled:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def document_identities(self, *args, **kwargs):
        self.started.set()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_a_stalled_lookup_degrades_to_nulls(monkeypatch) -> None:
    monkeypatch.setattr(document_refs, "_LOOKUP_TIMEOUT_SECONDS", 0.01)
    async with asyncio.timeout(5):
        [ref] = await DocumentRefResolver(_Stalled()).resolve(
            CONTEXT, [draft_from_payload(_payload(1))]
        )
    assert ref.document_id == "doc_1"
    assert ref.connection_id is None


@pytest.mark.asyncio
async def test_cancelling_the_caller_during_a_lookup_propagates() -> None:
    lookup = _Stalled()
    task = asyncio.create_task(
        DocumentRefResolver(lookup).resolve(CONTEXT, [draft_from_payload(_payload(1))])
    )
    await lookup.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
