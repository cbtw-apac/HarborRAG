"""Access service checks of documents: the final check of search results, and stored answers."""

from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
from harborrag_core.security.access_rules import Action, CandidateRef
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryDocument,
    canary_document_id,
    canary_version_id,
)
from harborrag_core.security.context import AccessScope
from harborrag_core.security.grants import CallerAccess
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import (
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    DropReason,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@dataclass(frozen=True)
class Hit:
    """A candidate hit for the final check.

    Attributes:
        label: Source, document name and version number of the hit.
        ref: Document and version the hit points at.
    """

    label: str
    ref: CandidateRef | None


def _ref_of(hit: Hit) -> CandidateRef | None:
    return hit.ref


def _hit(store: InMemoryAccessStore, source_key: str, name: str, number: int) -> Hit:
    document = CanaryDocument(source_key, name, "")
    facts = store.document(source_key, name)
    assert facts.document_id == canary_document_id(document)
    ref = CandidateRef(facts.document_id, canary_version_id(document, number))
    return Hit(f"{source_key}/{name}/{number}", ref)


async def _scope(store: InMemoryAccessStore, name: str) -> AccessScope:
    loaded = await store.load_key(store.key_id(name))
    assert loaded is not None
    access = CallerAccess(
        caller=loaded.caller,
        key_id=loaded.key_id,
        group_ids=loaded.group_ids,
        grants=loaded.grants,
        key_expires_at=loaded.expires_at,
    )
    service = AccessService(store, AccessServiceOptions(environment="dev"))
    context = await service.check_request(access, AccessRequest(Action.SEARCH))
    assert context.scope is not None
    return context.scope


@pytest.fixture
def store() -> InMemoryAccessStore:
    """An in-memory access store built from the canary corpus."""
    built, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    return built


def _service(store: InMemoryAccessStore) -> AccessService:
    return AccessService(store, AccessServiceOptions(environment="dev"))


@pytest.mark.asyncio
async def test_final_check_keeps_order_one_lookup_two_drops(store: InMemoryAccessStore) -> None:
    """The final check keeps permitted hits in order, drops the rest, in one facts lookup."""
    scope = await _scope(store, "hr.user")
    hits = [
        _hit(store, "recruiting", "note-2.md", 1),
        _hit(store, "employees", "canary.md", 1),
        _hit(store, "employees", "canary.md", 2),
        _hit(store, "tech", "canary.md", 1),
        _hit(store, "employees", "note-1.md", 1),
    ]
    store.calls["document_facts"] = 0

    result = await _service(store).final_check(scope, hits, ref=_ref_of)

    assert [hit.label for hit in result.kept] == [
        "recruiting/note-2.md/1",
        "employees/canary.md/2",
        "employees/note-1.md/1",
    ]
    assert store.calls["document_facts"] == 1
    assert dict(result.dropped) == {DropReason.NOT_ACTIVE: 1, DropReason.OUT_OF_SCOPE: 1}


@pytest.mark.asyncio
async def test_final_check_all_valid_reports_no_drops(store: InMemoryAccessStore) -> None:
    """When every hit is permitted, the final check keeps all of them and reports no drops."""
    scope = await _scope(store, "hr.user")
    hits = [_hit(store, "recruiting", "note-2.md", 1), _hit(store, "employees", "note-1.md", 1)]

    result = await _service(store).final_check(scope, hits, ref=_ref_of)

    assert result.kept == tuple(hits)
    assert dict(result.dropped) == {}


@pytest.mark.asyncio
async def test_final_check_unknown_document_is_dropped(store: InMemoryAccessStore) -> None:
    """A hit for a document the store does not know is dropped, and the valid one is kept."""
    scope = await _scope(store, "hr.user")
    ghost = Hit(
        "ghost",
        CandidateRef(DocumentId("doc_missing"), DocumentVersionId("ver_missing")),
    )
    valid = _hit(store, "employees", "note-1.md", 1)

    result = await _service(store).final_check(scope, [ghost, valid], ref=_ref_of)

    assert result.kept == (valid,)
    assert dict(result.dropped) == {DropReason.UNKNOWN_DOCUMENT: 1}


@pytest.mark.asyncio
async def test_final_check_nothing_scope_drops_everything(store: InMemoryAccessStore) -> None:
    """A caller whose scope covers nothing has every hit dropped as out of scope."""
    scope = await _scope(store, "nogroup.user")
    hits = [_hit(store, "employees", "note-1.md", 1), _hit(store, "recruiting", "note-1.md", 1)]

    result = await _service(store).final_check(scope, hits, ref=_ref_of)

    assert result.kept == ()
    assert dict(result.dropped) == {DropReason.OUT_OF_SCOPE: 2}


@pytest.mark.asyncio
async def test_final_check_duplicate_documents_make_one_lookup_with_distinct_ids(
    store: InMemoryAccessStore,
) -> None:
    """Hits that repeat a document make one lookup with the distinct document IDs only."""
    scope = await _scope(store, "hr.user")
    first = _hit(store, "employees", "note-1.md", 1)
    hits = [
        first,
        _hit(store, "employees", "note-1.md", 1),
        _hit(store, "recruiting", "note-1.md", 1),
    ]
    store.calls["document_facts"] = 0
    seen: list[int] = []
    original = store.document_facts

    async def spy(document_ids):  # type: ignore[no-untyped-def]  # test spy mirrors the port
        seen.append(len(list(document_ids)))
        return await original(document_ids)

    store.document_facts = spy  # type: ignore[method-assign]  # test spy

    result = await _service(store).final_check(scope, hits, ref=_ref_of)

    assert result.kept == tuple(hits)
    assert seen == [2]


@pytest.mark.asyncio
async def test_final_check_malformed_candidate_dropped_without_lookup(
    store: InMemoryAccessStore,
) -> None:
    """Hits with no document reference are dropped as malformed without any store lookup."""
    scope = await _scope(store, "hr.user")
    store.calls["document_facts"] = 0

    result = await _service(store).final_check(scope, [Hit("a", None), Hit("b", None)], ref=_ref_of)

    assert result.kept == ()
    assert dict(result.dropped) == {DropReason.MALFORMED: 2}
    assert store.calls["document_facts"] == 0


@pytest.mark.asyncio
async def test_final_check_empty_candidates_make_no_lookup(store: InMemoryAccessStore) -> None:
    """An empty candidate list returns nothing and makes no store lookup."""
    scope = await _scope(store, "hr.user")
    store.calls["document_facts"] = 0

    result = await _service(store).final_check(scope, [], ref=_ref_of)

    assert result.kept == ()
    assert dict(result.dropped) == {}
    assert store.calls["document_facts"] == 0


@pytest.mark.asyncio
async def test_out_of_scope_beats_not_active_for_the_drop_reason(
    store: InMemoryAccessStore,
) -> None:
    """A hit both outside the scope and superseded counts as out of scope, never as stale.

    ``eng.user`` reaches neither ``employees`` source, whose canary document has a superseded first
    version. Out-of-scope drops are drift and alert at a higher severity than routine staleness.

    Mutant killed: the ``_drop_reason`` checks swapped, so the version is compared first and the
    drift is labelled as routine staleness.
    """
    scope = await _scope(store, "eng.user")
    superseded = _hit(store, "employees", "canary.md", 1)
    active = canary_version_id(CanaryDocument("employees", "canary.md", ""), 2)
    assert store.document("employees", "canary.md").active_version_id == active

    result = await _service(store).final_check(scope, [superseded], ref=_ref_of)

    assert result.kept == ()
    assert dict(result.dropped) == {DropReason.OUT_OF_SCOPE: 1}


@pytest.mark.asyncio
async def test_final_check_store_unavailable_raises_and_returns_nothing(
    store: InMemoryAccessStore,
) -> None:
    """A store outage in the final check raises the unavailable error and returns no hits."""
    scope = await _scope(store, "hr.user")
    hits = [_hit(store, "employees", "note-1.md", 1)]
    store.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await _service(store).final_check(scope, hits, ref=_ref_of)


@pytest.mark.asyncio
async def test_readable_documents_are_known_active_and_in_scope(store: InMemoryAccessStore) -> None:
    """Of the documents asked about, only an ACTIVE one in scope is readable, in one lookup.

    The others are an EMPLOYEES note without an ACTIVE version, a TECH document outside
    hr.user's grants and an unknown document.

    Mutants killed: an unknown document counted as readable; the ACTIVE version or the
    labels not checked; one lookup per document.
    """
    scope = await _scope(store, "hr.user")
    readable = store.document("employees", "note-1.md")
    retired = replace(store.document("employees", "note-2.md"), active_version_id=None)
    foreign = store.document("tech", "canary.md")
    store.put_document(retired)
    store.calls["document_facts"] = 0

    result = await _service(store).readable_documents(
        scope,
        {
            readable.document_id,
            retired.document_id,
            foreign.document_id,
            DocumentId("doc_missing"),
        },
    )

    assert result == {readable.document_id}
    assert store.calls["document_facts"] == 1


@pytest.mark.asyncio
async def test_documents_in_scope_keep_a_retired_one_and_drop_a_foreign_one(
    store: InMemoryAccessStore,
) -> None:
    """Only the labels decide here: a retired document in scope counts, a foreign one never.

    Mutants killed: the ACTIVE version required, which hides a retired page from its own
    attachments; the labels not checked; an unknown document counted; an outage read as
    "none in scope".
    """
    scope = await _scope(store, "hr.user")
    retired = replace(store.document("employees", "note-2.md"), active_version_id=None)
    foreign = store.document("tech", "canary.md")
    store.put_document(retired)
    asked = {retired.document_id, foreign.document_id, DocumentId("doc_missing")}

    assert await _service(store).documents_in_scope(scope, asked) == {retired.document_id}

    store.fail = True
    with pytest.raises(HarborAuthorizationUnavailableError):
        await _service(store).documents_in_scope(scope, asked)


@pytest.mark.asyncio
async def test_readable_documents_store_unavailable_raises_unless_none_is_asked_about(
    store: InMemoryAccessStore,
) -> None:
    """An outage raises, so nobody takes it for "not readable"; no document needs no read."""
    scope = await _scope(store, "hr.user")
    document_id = store.document("employees", "note-1.md").document_id
    store.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await _service(store).readable_documents(scope, {document_id})

    assert await _service(store).readable_documents(scope, set()) == frozenset()
