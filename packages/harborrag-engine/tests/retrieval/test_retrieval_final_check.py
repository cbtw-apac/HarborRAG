"""Search candidates pass the access final check in the widening loop and after loading."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from harborrag_core.contracts import HarborConflictError
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.indexing import (
    HybridSearchQuery,
    VectorAccess,
    VectorFilter,
    VectorFilterCondition,
    VectorSearchResult,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.models.rerank import HarborRerankRequest
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId, ProjectId, TenantId
from harborrag_core.security import AccessContext, AccessScope, ScopeCoverage
from harborrag_core.security.access_rules import CandidateRef, DocumentFacts
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.retrieval.candidate_refs import candidate_ref, public_drop_counts
from harborrag_engine.retrieval.service.contracts import (
    RetrievalOptions,
    RetrievalPolicy,
    RetrievalStep,
    RuntimeRetrievalReport,
)
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import AccessService, AccessServiceOptions, DropReason
from harborrag_engine.testing.retrieval_fakes import (
    CanonicalTopology,
    FakeVectorRepository,
    SupersedingAccessStore,
    fake_access_store,
    fake_document,
    policy,
    resources,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("tenant-1")
SCOPE = AccessScope(
    tenant_id=TENANT,
    coverage=ScopeCoverage.PARTIAL,
    project_ids=frozenset({ProjectId("prj_test")}),
)
ACCESS = AccessContext(principal_id="user:usr_reader", tenant_id=TENANT, scope=SCOPE)
ISSUE = "jira://DEMO/DEMO-1"
FIELDS_FILTER = VectorFilter(
    must=[VectorFilterCondition(field="fields.skill_set", value="Data Engineering")]
)


def _text(index: int) -> str:
    """Return the passage text of hit ``index``, unique per hit."""
    return f"Passage {index} on activity timeouts."


def _hit(index: int, *, content_hash: str | None = None) -> VectorSearchResult:
    """Build evidence hit ``index`` of ``document-<index>`` at ``version-<index>``.

    Hits that share ``content_hash`` share one subject, so they collapse as duplicates.
    """
    payload: dict[str, object] = {
        "chunk_id": f"chunk-{index}",
        "document_id": f"document-{index}",
        "document_version_id": f"version-{index}",
        "record_kind": "evidence",
        "chunk_kind": ["text"],
        "connector_type": "local",
        "content": _text(index),
    }
    if content_hash is not None:
        payload["content_hash"] = content_hash
        payload["parent_source_item_id"] = ISSUE
    return VectorSearchResult(
        id=f"point-{index}", score=0.9, raw_score=0.9, relevance=0.9, payload=payload
    )


def _store(count: int, *, superseded: Iterable[int] = ()) -> InMemoryAccessStore:
    """Return a store of ``document-0`` to ``document-<count - 1>``, some superseded."""
    store = InMemoryAccessStore()
    _put_documents(store, count, superseded=superseded)
    return store


def _put_documents(store: InMemoryAccessStore, count: int, *, superseded: Iterable[int]) -> None:
    """Put ``count`` documents at ``version-<index>``, the ``superseded`` ones at a newer one."""
    newer = set(superseded)
    for index in range(count):
        version = f"version-{index}-next" if index in newer else f"version-{index}"
        store.put_document(fake_document(f"document-{index}", version))


class RankedVectors(FakeVectorRepository):
    """The fake vector store, whose hybrid search returns the top of a fixed ranking.

    Args:
        ranking: Hits, best first.
    """

    def __init__(self, ranking: Iterable[VectorSearchResult]) -> None:
        super().__init__()
        self._ranking = list(ranking)

    async def hybrid_search(
        self,
        query: HybridSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Check and record the query like the fake, then return its ``top_k`` best hits."""
        await super().hybrid_search(query, access=access, context=context)
        return self._ranking[: query.top_k]

    def window_sizes(self) -> list[int]:
        """Return the ``top_k`` of every hybrid query, in order."""
        return [query.top_k for query, _ in self.hybrid_queries]


class NoHits(FakeVectorRepository):
    """The fake vector store with nothing that matches the query."""

    def _results(self, collection: str) -> list[VectorSearchResult]:
        """Return no hit."""
        del collection
        return []


class FieldVectors(FakeVectorRepository):
    """The fake vector store, whose ``fields.*`` trace finds one issue.

    Attributes:
        field_accesses: The access of every ``distinct_values`` call.
    """

    field_accesses: list[VectorAccess]

    def __init__(self) -> None:
        super().__init__()
        self.field_accesses = []

    async def distinct_values(
        self, index_name: str, field: str, **options: object
    ) -> tuple[str, ...]:
        """Check and record the read like the fake, then return the one issue.

        Args:
            index_name: Index the trace reads.
            field: Payload field whose values are traced.
            **options: The port's keyword arguments, ``access`` among them.

        Returns:
            The one traced issue.
        """
        await super().distinct_values(index_name, field, **options)  # type: ignore[arg-type]  # the port's keywords, passed through
        self.field_accesses.append(options["access"])  # type: ignore[arg-type]  # the port's access argument
        return (ISSUE,)


class SnapshotTripwire(CanonicalTopology):
    """A topology store whose permission snapshots are over budget or fail when read."""

    async def allowed_document_ids(
        self, tenant_id: str, *, access: object | None, limit: int = 10000
    ) -> tuple[str, ...]:
        """Refuse the enumeration as over the budget."""
        raise HarborConflictError("authorized document enumeration exceeds the configured budget")

    async def allowed_source_scope_ids(
        self, tenant_id: str, *, access: object | None, limit: int = 10000
    ) -> tuple[str, ...]:
        """Return one readable source scope."""
        return ("scope-1",)

    async def authorized_document_ids(
        self, tenant_id: str, document_ids: object, *, access: object | None
    ) -> set[str]:
        """Fail: the search path must not read the permission snapshot."""
        raise AssertionError("the search path read the permission snapshot")


class FailingAfterFirstLookup(InMemoryAccessStore):
    """An access store that answers its first ``document_facts`` lookup, then cannot be read."""

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        """Answer from the stored facts, then fail every later lookup."""
        facts = await super().document_facts(document_ids)
        self.fail = True
        return facts


class RecordingTelemetry:
    """Retrieval telemetry that records every final-check drop count and traces nothing.

    Attributes:
        drops: Each recorded drop count, in call order.
    """

    drops: list[dict[DropReason, int]]

    def __init__(self) -> None:
        self.drops = []

    def record_final_check_drops(self, dropped: Mapping[DropReason, int]) -> None:
        """Record a copy of ``dropped``."""
        self.drops.append(dict(dropped))

    def retrieval_step(self, step: RetrievalStep) -> AbstractContextManager[object]:
        """Return a context that traces nothing."""
        del step
        return nullcontext()


class RecordingRerankClient:
    """A rerank client that keeps the order it is given and records each passage it sees.

    Attributes:
        seen: Text of every passage sent to the model.
    """

    seen: list[str]

    def __init__(self) -> None:
        self.seen = []

    async def arerank(self, *, request: HarborRerankRequest) -> SimpleNamespace:
        """Record the passages and score them in the order given."""
        self.seen.extend(str(document.content) for document in request.documents)
        return SimpleNamespace(
            results=tuple(
                SimpleNamespace(index=index, relevance_score=0.9 - 0.01 * index)
                for index in range(len(request.documents))
            )
        )


def _service(
    vectors: FakeVectorRepository,
    store: InMemoryAccessStore,
    *,
    retrieval_policy: RetrievalPolicy | None = None,
    telemetry: RecordingTelemetry | None = None,
) -> RuntimeRetrievalService:
    """Build a retrieval service over ``vectors`` whose final check reads ``store``."""
    return RuntimeRetrievalService(
        resources=resources(
            vectors=vectors, access=AccessService(store, AccessServiceOptions(environment="dev"))
        ),
        policy=retrieval_policy or policy(),
        telemetry=telemetry,
    )


def _visible(report: RuntimeRetrievalReport) -> dict[str, object]:
    """Return what a caller sees of a report: its results and every diagnostic but timing."""
    diagnostics = asdict(report.diagnostics)
    diagnostics.pop("duration_ms")
    return {"results": report.results, "diagnostics": diagnostics}


@pytest.mark.asyncio
async def test_top_k_full_when_drops_below_margin() -> None:
    """Five superseded hits among 50 still leave a full page from one over-fetched query.

    Mutant killed: a hard-coded oversample of 3, which queries 30 instead of 50.
    """
    vectors = RankedVectors(_hit(index) for index in range(50))
    store = _store(50, superseded=range(5))
    service = _service(vectors, store, retrieval_policy=replace(policy(), over_fetch_factor=5))

    report = await service.retrieve("timeouts", tenant_id="tenant-1", top_k=10, access=ACCESS)

    assert [
        (result.metadata["document_id"], result.metadata["document_version_id"])
        for result in report.results
    ] == [(f"document-{index}", f"version-{index}") for index in range(5, 15)]
    assert vectors.window_sizes() == [50]
    assert store.calls["document_facts"] == 2


@pytest.mark.parametrize(
    ("factor", "expectation"),
    [
        pytest.param(0, pytest.raises(ValueError, match="over-fetch factor"), id="0_refused"),
        pytest.param(1, nullcontext(), id="1_accepted"),
        pytest.param(10, nullcontext(), id="10_accepted"),
        pytest.param(11, pytest.raises(ValueError, match="over-fetch factor"), id="11_refused"),
    ],
)
def test_over_fetch_factor_bounds(factor: int, expectation: AbstractContextManager[object]) -> None:
    """An over-fetch factor from 1 to 10, both ends included, is kept; any other is refused.

    Mutants killed:
    - ``0_refused``, ``11_refused``: the range check removed, which lets a factor of 0 search
      a minimum window whatever ``top_k`` is, or a factor above 10 read far past the page.
    - ``1_accepted``: the lower end made exclusive (``1 < factor <= 10``).
    - ``10_accepted``: the upper end made exclusive (``1 <= factor < 10``).
    """
    with expectation:
        assert replace(policy(), over_fetch_factor=factor).over_fetch_factor == factor


@pytest.mark.asyncio
async def test_reranker_sees_only_checked_candidates() -> None:
    """A version superseded after the search is dropped before the reranker sees it.

    Mutants killed: the post-load check deleted; the post-load check placed after the rerank.
    """
    store = SupersedingAccessStore([fake_document("document-0", "version-0-next")])
    _put_documents(store, 3, superseded=())
    client = RecordingRerankClient()
    service = RuntimeRetrievalService(
        resources=replace(
            resources(
                vectors=RankedVectors(_hit(index) for index in range(3)),
                access=AccessService(store, AccessServiceOptions(environment="dev")),
            ),
            rerank_client=client,
        ),
        policy=policy(),
    )

    report = await service.retrieve(
        "timeouts",
        tenant_id="tenant-1",
        top_k=3,
        options=RetrievalOptions(rerank=True),
        access=ACCESS,
    )

    assert client.seen == [_text(1), _text(2)]
    assert [result.id for result in report.results] == ["chunk-1", "chunk-2"]
    assert store.calls["document_facts"] == 2


@pytest.mark.asyncio
async def test_superseded_version_dropped_and_counted_once() -> None:
    """A superseded hit seen by two widening passes is counted once, by reason.

    The first window holds the superseded hit and copies of one passage, so it widens.

    Mutants killed: drops counted on every widening pass; the loop and post-load drops
    counted twice.
    """
    ranking = [
        _hit(0),
        *(_hit(index, content_hash="same") for index in range(1, 20)),
        _hit(20),
    ]
    vectors = RankedVectors(ranking)
    telemetry = RecordingTelemetry()
    service = _service(vectors, _store(21, superseded=[0]), telemetry=telemetry)

    report = await service.retrieve("timeouts", tenant_id="tenant-1", top_k=2, access=ACCESS)

    assert len(vectors.window_sizes()) >= 2
    assert [result.id for result in report.results] == ["chunk-1", "chunk-20"]
    assert telemetry.drops == [{DropReason.NOT_ACTIVE: 1}]
    assert report.diagnostics.stale_candidates == 1


@pytest.mark.asyncio
async def test_out_of_scope_drop_is_invisible_in_diagnostics() -> None:
    """A hit the store labels outside the caller's scope reports like no match at all.

    The vector labels say ``prj_test`` but the store says another project: drift.

    Mutant killed: ``candidate_hits`` counts raw hits.
    """
    store = InMemoryAccessStore()
    store.put_document(
        fake_document(
            "document-1", "version-1", labels=SourceLabels("tenant-1", "prj_other", "src_other")
        )
    )
    telemetry = RecordingTelemetry()

    hidden = await _service(FakeVectorRepository(), store, telemetry=telemetry).retrieve(
        "timeouts", tenant_id="tenant-1", access=ACCESS
    )
    nothing = await _service(NoHits(), fake_access_store()).retrieve(
        "timeouts", tenant_id="tenant-1", access=ACCESS
    )

    assert hidden.results == ()
    assert _visible(hidden) == _visible(nothing)
    assert telemetry.drops == [{DropReason.OUT_OF_SCOPE: 1}]


@pytest.mark.asyncio
async def test_final_check_unavailable_fails_the_search_with_no_results() -> None:
    """A permission store that cannot be read fails the search instead of answering empty.

    Mutant killed: the error swallowed into an empty result.
    """
    store = fake_access_store()
    store.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await _service(FakeVectorRepository(), store).retrieve(
            "timeouts", tenant_id="tenant-1", access=ACCESS
        )

    assert store.calls["document_facts"] == 1


@pytest.mark.asyncio
async def test_post_load_final_check_unavailable_fails_the_search() -> None:
    """A permission store lost between the search and the post-load check fails the search.

    The search's own check passes, so the error comes from the check after loading.

    Mutant killed: the post-load ``final_check`` wrapped in ``try``/``except``, keeping the
    loaded candidates (fail open) or returning an empty result (an outage that looks like no
    match).
    """
    store = FailingAfterFirstLookup()
    _put_documents(store, 2, superseded=())

    with pytest.raises(HarborAuthorizationUnavailableError):
        await _service(FakeVectorRepository(), store).retrieve(
            "timeouts", tenant_id="tenant-1", access=ACCESS
        )

    assert store.calls["document_facts"] == 2


@pytest.mark.asyncio
async def test_post_load_out_of_scope_drop_is_not_a_candidate_hit() -> None:
    """A hit relabelled out of scope after the search is not counted as a candidate hit.

    The store moves ``document-0`` to another project between the two checks: drift.

    Mutant killed: ``candidate_hits`` counts the search's kept hits without removing the
    post-load out-of-scope drops.
    """
    store = SupersedingAccessStore(
        [
            fake_document(
                "document-0", "version-0", labels=SourceLabels("tenant-1", "prj_other", "src_other")
            )
        ]
    )
    _put_documents(store, 2, superseded=())
    telemetry = RecordingTelemetry()
    service = _service(RankedVectors(_hit(index) for index in range(2)), store, telemetry=telemetry)

    report = await service.retrieve("timeouts", tenant_id="tenant-1", top_k=2, access=ACCESS)

    assert [result.id for result in report.results] == ["chunk-1"]
    diagnostics = report.diagnostics
    assert diagnostics.candidate_hits == 1
    assert (
        diagnostics.stale_candidates,
        diagnostics.unpublished_candidates,
        diagnostics.malformed_candidates,
    ) == (0, 0, 0)
    assert telemetry.drops == [{DropReason.OUT_OF_SCOPE: 1}]


@pytest.mark.asyncio
async def test_fields_filter_traces_only_in_scope_items() -> None:
    """A ``fields.*`` trace reads within the caller's scope, even when snapshots are over budget.

    Mutants killed: the over-budget refusal left in place; the trace read without the scope.
    """
    vectors = FieldVectors()
    service = RuntimeRetrievalService(
        resources=replace(
            resources(vectors=vectors),
            topology_repository=SnapshotTripwire(),  # type: ignore[arg-type]  # snapshot tripwire
        ),
        policy=policy(),
    )

    report = await service.retrieve(
        "data pipelines",
        tenant_id="tenant-1",
        access=ACCESS,
        options=RetrievalOptions(filters=FIELDS_FILTER),
    )

    assert vectors.field_accesses == [SCOPE]
    assert [result.id for result in report.results] == ["chunk-1"]


@pytest.mark.asyncio
async def test_search_path_reads_no_permission_snapshot() -> None:
    """The search reads no permission snapshot: the final check is its only permission read.

    Mutant killed: ``RetrievalPermissions.validate`` left on the search path, before the
    topology step or after loading.
    """
    store = fake_access_store()
    service = RuntimeRetrievalService(
        resources=replace(
            resources(
                vectors=FakeVectorRepository(),
                access=AccessService(store, AccessServiceOptions(environment="dev")),
            ),
            topology_repository=SnapshotTripwire(),  # type: ignore[arg-type]  # snapshot tripwire
        ),
        policy=policy(),
    )

    report = await service.retrieve("timeouts", tenant_id="tenant-1", access=ACCESS)

    assert [result.id for result in report.results] == ["chunk-1"]
    assert store.calls["document_facts"] == 2


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"document_version_id": "version-1"}, id="no_document"),
        pytest.param({"document_id": "document-1"}, id="no_version"),
        pytest.param({"document_id": " ", "document_version_id": "version-1"}, id="blank_document"),
        pytest.param({"document_id": "document-1", "document_version_id": ""}, id="blank_version"),
        pytest.param({"document_id": 1, "document_version_id": "version-1"}, id="not_text"),
    ],
)
def test_candidate_ref_is_none_without_both_ids(payload: dict[str, object]) -> None:
    """A hit without a non-blank document and version ID has no reference, so it is malformed.

    Mutants killed, one per case:
    - ``no_document``: only the version ID checked, so a hit with no document gets a reference.
    - ``no_version``: only the document ID checked, so a hit with no version gets a reference.
    - ``blank_document``: the document ID not stripped, so a blank document is looked up.
    - ``blank_version``: the version ID not stripped, so a blank version is compared.
    - ``not_text``: ``isinstance`` dropped, so a number becomes a document ID.
    """
    hit = VectorSearchResult(id="point-1", score=0.9, raw_score=0.9, payload=payload)

    assert candidate_ref(hit) is None


def test_candidate_ref_reads_the_document_and_version() -> None:
    """A hit's reference is the document and version its payload names.

    Mutant killed: the version taken from the document ID, so no hit would match its
    ACTIVE version.
    """
    assert candidate_ref(_hit(1)) == CandidateRef(
        DocumentId("document-1"), DocumentVersionId("version-1")
    )


def test_public_drop_counts_leave_out_of_scope_out() -> None:
    """Public counts are stale, unpublished and malformed; out-of-scope drops are never shown.

    Mutant killed: out-of-scope drops added to a public count.
    """
    dropped = {
        DropReason.NOT_ACTIVE: 1,
        DropReason.UNKNOWN_DOCUMENT: 2,
        DropReason.MALFORMED: 3,
        DropReason.OUT_OF_SCOPE: 4,
    }

    assert public_drop_counts(dropped) == (1, 2, 3)
    assert public_drop_counts({}) == (0, 0, 0)
