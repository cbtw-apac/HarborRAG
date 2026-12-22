"""A search never returns a chunk its caller may not read.

The real retrieval service searches a real Qdrant, embedded or a server, loaded with the
canary corpus, and checks candidates against an in-memory permission store seeded from the
same corpus. The final check would hide a Qdrant filter that reads too much, so each test
also looks at what reached Qdrant: the filters of the raw calls, or the out-of-scope drops.
"""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
from qdrant_client import models as qm

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_core.ingestion.labels import LABEL_PROJECT_KEY, LABEL_SOURCE_KEY, LABEL_TENANT_KEY
from harborrag_core.schemas.ids import ProjectId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    CanaryDocument,
    ExpectedAccess,
    canary_document_id,
    canary_source_id,
    canary_version_id,
)
from harborrag_engine.retrieval import RetrievalLane
from harborrag_engine.retrieval.service.contracts import RuntimeRetrievalReport
from harborrag_engine.security import DropReason
from harborrag_runtime.testing.acl_world import (
    DRIFT_TOKEN,
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_search_world,
)

pytestmark = [pytest.mark.acl, pytest.mark.asyncio(loop_scope="module")]

CANARY_TOKEN = re.compile(r"CANARY(?:-[A-Z]+)+")
"""A canary token, such as ``CANARY-EMPLOYEES`` or ``CANARY-EMPLOYEES-SUPERSEDED``, matched whole."""
ALL_CANARIES = frozenset(source.canary for source in CANARY_CORPUS.sources)
ENG_SCOPE_FILTER = qm.Filter(
    must=[
        qm.FieldCondition(key=LABEL_TENANT_KEY, match=qm.MatchValue(value=TENANT_A)),
        qm.Filter(
            should=[
                qm.FieldCondition(key=LABEL_PROJECT_KEY, match=qm.MatchAny(any=[PROJECT_INTERNAL])),
                qm.FieldCondition(
                    key=LABEL_SOURCE_KEY, match=qm.MatchAny(any=[str(canary_source_id("tech"))])
                ),
            ]
        ),
    ]
)
"""The access filter of ``eng.user``: its tenant, its project arm and its source arm."""
RAW_CALL_FILTER_KEYS = ("query_filter", "facet_filter", "scroll_filter", "count_filter")
"""Keyword a raw Qdrant call passes its filter under: search, facet, scan or count."""


@pytest.fixture
def world(shared_world: CanarySearchWorld) -> CanarySearchWorld:
    """Return the module's shared world: no test here changes its points or its store."""
    return shared_world


def _expected(key_name: str) -> ExpectedAccess:
    """Return what the key must and must not find."""
    return next(expected for expected in CANARY_CORPUS.expected if expected.key_name == key_name)


def _document(source_key: str, name: str) -> CanaryDocument:
    """Return the corpus document of a source by its file name."""
    return next(
        document
        for document in CANARY_CORPUS.documents
        if document.source_key == source_key and document.name == name
    )


def _tokens(report: RuntimeRetrievalReport) -> set[str]:
    """Return every canary token in the report's results, with each token's shorter prefixes.

    Results are read with their metadata. ``CANARY-EMPLOYEES-SUPERSEDED`` also counts as
    ``CANARY-EMPLOYEES``, so a ``never_find`` naming the EMPLOYEES canary catches a superseded EMPLOYEES point.
    """
    tokens: set[str] = set()
    for token in CANARY_TOKEN.findall(repr(report.results)):
        parts = token.split("-")
        tokens.update("-".join(parts[:end]) for end in range(2, len(parts) + 1))
    return tokens


def _document_ids(report: RuntimeRetrievalReport) -> set[object]:
    """Return the document ID of every result."""
    return {result.metadata["document_id"] for result in report.results}


def _scores(report: RuntimeRetrievalReport) -> list[float]:
    """Return the fused score of each result, best first."""
    return [result.score for result in report.results]


def _unranked(report: RuntimeRetrievalReport) -> dict[str, RetrievalResult]:
    """Return each result by ID, without the fused scores its rank gives it."""
    return {
        result.id: replace(
            result,
            score=0.0,
            metadata={key: value for key, value in result.metadata.items() if key != "raw_score"},
        )
        for result in report.results
    }


def _no_out_of_scope_drop(world: CanarySearchWorld) -> bool:
    """Tell whether no search of the world read a point outside its caller's scope."""
    return all(DropReason.OUT_OF_SCOPE not in drops for drops in world.drops)


def _source_scope(source_key: str) -> VectorFilter:
    """Return the caller filter ``source_scope_id == canary-<source_key>``."""
    return VectorFilter(
        must=[
            VectorFilterCondition(
                field="source_scope_id",
                operator=FilterOperator.EQUALS,
                value=f"canary-{source_key}",
            )
        ]
    )


def _filter_of(call: dict[str, object]) -> object:
    """Return the filter a raw call reads with, whatever its kind, or ``None`` without one."""
    return next((call[key] for key in RAW_CALL_FILTER_KEYS if key in call), None)


def _carries(query_filter: object, scope_filter: qm.Filter) -> bool:
    """Tell whether a raw call's filter is the scope filter or holds it under ``must``."""
    if not isinstance(query_filter, qm.Filter):
        return False
    return query_filter == scope_filter or scope_filter in (query_filter.must or [])


async def test_eng_user_finds_no_employees_chunk_and_every_query_carries_the_scope(
    world: CanarySearchWorld,
) -> None:
    """eng.user's hybrid search for the EMPLOYEES canary reads and returns only its own scope.

    The dense-similarity call carries the same filter, but this corpus never makes it: every
    point in scope fits the dense lane's candidate limit, so no page hit is sparse-only.

    Mutants killed: the access filter dropped from the hybrid search's sparse call, and from
    its dense call. The results alone would not show either, because the final check removes
    the extra candidate; the filters of the raw calls do. Also killed: a superseded EMPLOYEES point
    reaching eng.user, whose text holds only ``CANARY-EMPLOYEES-SUPERSEDED``.
    """
    report = await world.search("eng.user", "CANARY-EMPLOYEES")

    expected = _expected("eng.user")
    assert _tokens(report) & expected.never_find == set()
    assert _tokens(report) & ALL_CANARIES == expected.must_find
    assert {call.get("using") for call in world.raw_calls} >= {"dense", "sparse"}
    assert all(_carries(_filter_of(call), ENG_SCOPE_FILTER) for call in world.raw_calls)


@pytest.mark.parametrize("lane", [RetrievalLane.HYBRID, RetrievalLane.SPARSE], ids=str)
@pytest.mark.parametrize("expected", CANARY_CORPUS.expected, ids=lambda item: item.key_name)
async def test_every_key_finds_exactly_its_canaries(
    world: CanarySearchWorld, expected: ExpectedAccess, lane: RetrievalLane
) -> None:
    """Searching each canary token finds it exactly when the key may read its source.

    The dense lane returns every point in scope, so a hybrid search finds more canaries than
    the one searched for; only the searched token is compared with ``must_find``.

    Mutants killed: the project arm left out of the access filter, so eng.user loses the
    internal engineering canary; ``scope_for`` widening a source-only grant to its whole
    project, so hr.user finds the TECH canary. The positive half also kills a final check
    that drops every candidate.
    """
    for token in sorted(ALL_CANARIES):
        report = await world.search(expected.key_name, token, lane=lane)

        assert _tokens(report) & {token} == expected.must_find & {token}, token
        assert _tokens(report) & expected.never_find == set(), token
    assert _no_out_of_scope_drop(world)


async def test_narrowing_to_employees_is_not_found_and_a_source_filter_only_narrows(
    world: CanarySearchWorld,
) -> None:
    """Naming the EMPLOYEES source is not found, and a caller filter only narrows the scope.

    Mutant killed: the caller filter combined with the scope by OR, so the EMPLOYEES filter reads
    the scope's sources too, and the TECH filter returns the internal engineering canary.
    """
    with pytest.raises(HarborNotFoundError) as refused:
        await world.search(
            "eng.user",
            "CANARY-EMPLOYEES",
            narrowing=Narrowing(source_ids=frozenset({canary_source_id("employees")})),
        )
    assert str(refused.value) == "not found"
    assert world.raw_calls == []

    employees = await world.search(
        "eng.user", "CANARY-EMPLOYEES", filters=_source_scope("employees")
    )
    tech = await world.search("eng.user", "CANARY-TECH", filters=_source_scope("tech"))

    assert employees.results == ()
    assert _document_ids(tech) == {
        canary_document_id(document)
        for document in CANARY_CORPUS.documents
        if document.source_key == "tech"
    }
    assert _no_out_of_scope_drop(world)


async def test_user_should_cannot_widen_access(world: CanarySearchWorld) -> None:
    """A caller ``should`` naming an EMPLOYEES document gives eng.user nothing outside its scope.

    The ``should`` names documents by ``document_id``. A literal ``fields.*`` key would be
    refused first, because the evidence collection indexes no ``fields.*`` path.

    Mutant killed: the caller ``should`` merged into the scope's source and project arms,
    which lets Qdrant read the EMPLOYEES canary and return eng.user's other documents.
    """
    employees_canary = canary_document_id(_document("employees", CANARY_DOCUMENT_NAME))
    tech_canary = canary_document_id(_document("tech", CANARY_DOCUMENT_NAME))

    employees_only = await world.search(
        "eng.user",
        "CANARY-EMPLOYEES",
        filters=VectorFilter(
            should=[
                VectorFilterCondition(
                    field="document_id", operator=FilterOperator.EQUALS, value=employees_canary
                )
            ]
        ),
    )
    with_tech = await world.search(
        "eng.user",
        "CANARY-EMPLOYEES",
        filters=VectorFilter(
            should=[
                VectorFilterCondition(
                    field="document_id",
                    operator=FilterOperator.IN,
                    value=[employees_canary, tech_canary],
                )
            ]
        ),
    )

    assert employees_only.results == ()
    assert _document_ids(with_tech) == {tech_canary}
    assert _no_out_of_scope_drop(world)


async def test_superseded_employees_version_dropped_and_counted_once(
    world: CanarySearchWorld,
) -> None:
    """hr.user never gets the superseded EMPLOYEES canary, and its drop is counted once.

    Mutants killed: the final check without its version comparison, and the request's drops
    adding the search's last pass twice.
    """
    employees_canary = _document("employees", CANARY_DOCUMENT_NAME)

    report = await world.search("hr.user", STALE_EMPLOYEES_TOKEN)

    versions = {result.metadata["document_version_id"] for result in report.results}
    assert canary_version_id(employees_canary, 1) not in versions
    assert canary_version_id(employees_canary, 2) in versions
    assert STALE_EMPLOYEES_TOKEN not in _tokens(report)
    assert report.diagnostics.stale_candidates == 1
    assert world.drops == [{DropReason.NOT_ACTIVE: 1}]


async def test_drift_point_dropped_as_out_of_scope_and_invisible(qdrant_url: str | None) -> None:
    """A point whose labels disagree with the store is dropped, and the caller cannot tell.

    The drift point carries TECH labels but the document ID of an EMPLOYEES note. The same eng.user
    search runs in a world with it and in one without it. The deterministic embedder puts
    every point in scope in the dense lane, so comparing with a search for an unknown token
    would prove nothing.

    Texts of equal length tie in the dense lane, and Qdrant orders tied points differently
    once the collection holds one more point. So the results are compared as the fused score
    at each rank and the passages without their rank-derived scores, not as one ordered list.

    Mutant killed: public diagnostics that count the out-of-scope drop as unpublished.
    """
    async with canary_search_world(qdrant_url=qdrant_url, drift=True) as drifted:
        with_drift = await drifted.search("eng.user", DRIFT_TOKEN)
        drift_drops = list(drifted.drops)
    async with canary_search_world(qdrant_url=qdrant_url) as plain:
        without_drift = await plain.search("eng.user", DRIFT_TOKEN)

    assert _scores(with_drift) == _scores(without_drift)
    assert _unranked(with_drift) == _unranked(without_drift)
    assert _tokens(without_drift) & ALL_CANARIES == _expected("eng.user").must_find
    assert DRIFT_TOKEN not in _tokens(with_drift)
    assert replace(with_drift.diagnostics, duration_ms=0.0) == replace(
        without_drift.diagnostics, duration_ms=0.0
    )
    assert drift_drops == [{DropReason.OUT_OF_SCOPE: 1}]


async def test_nogroup_user_gets_empty_without_embedding_or_qdrant(
    world: CanarySearchWorld,
) -> None:
    """A key without groups gets no result, before any embedding or Qdrant call.

    Mutant killed: the empty-scope short-circuit moved after the query embedding.
    """
    report = await world.search("nogroup.user", "CANARY-TECH")

    assert report.results == ()
    assert world.raw_calls == []
    assert world.embed_requests == []
    assert world.drops == []

    control = await world.search("workflow.service", "CANARY-TECH")

    assert "CANARY-TECH" in _tokens(control)
    assert world.raw_calls != []
    assert world.embed_requests != []


async def test_partly_covered_project_narrows_to_its_covered_sources(
    world: CanarySearchWorld,
) -> None:
    """hr.user naming project A gets the EMPLOYEES and RECRUITING canaries only, not a refusal.

    Mutant killed: a partly covered project narrowed to the whole project, which reads and
    returns the TECH and NOGRANT canaries.
    """
    report = await world.search(
        "hr.user",
        "CANARY-EMPLOYEES CANARY-RECRUITING CANARY-TECH CANARY-NOGRANT",
        narrowing=Narrowing(project_ids=frozenset({ProjectId(PROJECT_A)})),
    )

    assert _tokens(report) & ALL_CANARIES == {"CANARY-EMPLOYEES", "CANARY-RECRUITING"}
    assert _no_out_of_scope_drop(world)
