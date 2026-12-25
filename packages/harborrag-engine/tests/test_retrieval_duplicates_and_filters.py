"""Repeated text is collapsed with backfill, and unindexed filter keys are refused."""

from __future__ import annotations

import math

import pytest
from jsonschema import Draft202012Validator
from test_authoritative_retrieval import CONTEXT, SCOPE, SearchRepository, access_with

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_core.schemas.vector import VectorSearchResult
from harborrag_engine.ingestion.projections.vector import (
    EVIDENCE_PAYLOAD_INDEXES,
    SourceFieldIndex,
    VectorProjectionPolicy,
)
from harborrag_engine.ingestion.projections.vector.vector_store import SOURCE_LABEL_INDEXES
from harborrag_engine.retrieval import (
    AuthoritativeProjectionSearch,
    AuthoritativeSearchRequest,
    RetrievalLane,
)
from harborrag_engine.retrieval.duplicates import collapse_duplicates, duplicate_identity
from harborrag_engine.retrieval.evidence_filters import (
    evidence_filters_schema,
    validate_evidence_filter,
    validate_evidence_filter_keys,
)

pytestmark = pytest.mark.unit


def _hit(index: int, content_hash: str | None, subject: str | None = None) -> VectorSearchResult:
    payload: dict[str, object] = {
        "chunk_id": f"chunk-{index}",
        "document_id": f"document-{index}",
        "document_version_id": f"active-{index}",
    }
    if subject is not None:
        payload["parent_source_item_id"] = subject
    if content_hash is not None:
        payload["content_hash"] = content_hash
    return VectorSearchResult(id=f"point-{index}", score=0.9, raw_score=0.9, payload=payload)


def _search(evidence: list[VectorSearchResult]) -> AuthoritativeProjectionSearch:
    return AuthoritativeProjectionSearch(
        SearchRepository(evidence),
        access_with({f"document-{index}": f"active-{index}" for index in range(100)}),
        over_fetch_factor=3,
    )


def test_collapse_keeps_the_best_ranked_copy_and_never_merges_unhashed_hits() -> None:
    """Only the first of several hits with one hash stays; hits without a hash all stay."""
    items = [("a", "h1"), ("b", "h1"), ("c", None), ("d", None), ("e", "h2"), ("f", "h1")]

    kept, collapsed = collapse_duplicates(items, lambda item: item[1])

    assert [name for name, _ in kept] == ["a", "c", "d", "e"]
    assert collapsed == 2


def test_duplicates_past_the_page_are_not_counted_as_collapsed() -> None:
    """A duplicate beyond the page limit is never reached, so it is not counted."""
    items = [("a", "h1"), ("b", "h2"), ("c", "h1")]

    _, collapsed = collapse_duplicates(items, lambda item: item[1], limit=2)

    assert collapsed == 0


@pytest.mark.asyncio
async def test_a_page_of_one_repeated_comment_is_backfilled_with_distinct_hits() -> None:
    """Five copies of one file attached to one issue become one hit plus four others."""
    evidence = [
        *(_hit(index, "bounced", subject="jira://ENG/ENG-1") for index in range(5)),
        *(_hit(index, f"distinct-{index}") for index in range(5, 20)),
    ]

    result = await _search(evidence).search(
        AuthoritativeSearchRequest(lane=RetrievalLane.DENSE, top_k=5, dense_vector=(1.0,)),
        access=SCOPE,
        context=CONTEXT,
    )

    assert [candidate.id for candidate in result.candidates] == [
        "point-0",
        "point-5",
        "point-6",
        "point-7",
        "point-8",
    ]
    assert result.diagnostics.collapsed_count == 4


def test_the_same_text_on_different_subjects_is_different_evidence() -> None:
    """The same approval text on two different issues says two things."""
    issue_a = {"content_hash": "passed", "source_item_id": "jira://ENG/ENG-1"}
    attachment_a = {"content_hash": "passed", "parent_source_item_id": "jira://ENG/ENG-1"}
    issue_b = {"content_hash": "passed", "source_item_id": "jira://ENG/ENG-2"}

    kept, collapsed = collapse_duplicates([issue_a, issue_b, attachment_a], duplicate_identity)

    assert kept == (issue_a, issue_b)
    assert collapsed == 1
    assert duplicate_identity({"source_item_id": "jira://ENG/ENG-1"}) is None


@pytest.mark.asyncio
async def test_the_window_widens_when_it_holds_too_few_distinct_hits() -> None:
    """A window full of copies is searched again with a wider window."""
    evidence = [
        *(_hit(index, "same", subject="jira://ENG/ENG-1") for index in range(30)),
        *(_hit(index, f"distinct-{index}") for index in range(30, 40)),
    ]
    repository = SearchRepository(evidence)
    search = AuthoritativeProjectionSearch(
        repository,
        access_with({f"document-{index}": f"active-{index}" for index in range(40)}),
        over_fetch_factor=3,
    )

    result = await search.search(
        AuthoritativeSearchRequest(lane=RetrievalLane.DENSE, top_k=3, dense_vector=(1.0,)),
        access=SCOPE,
        context=CONTEXT,
    )

    assert [candidate.id for candidate in result.candidates] == [
        "point-0",
        "point-30",
        "point-31",
    ]
    assert [query.top_k for query, _ in repository.dense_queries][0] == 20
    assert len(repository.dense_queries) == 2


def test_indexed_keys_and_prefixed_families_are_accepted() -> None:
    """Indexed keys and the ``fields.`` and ``facet.`` families pass key validation."""
    validate_evidence_filter_keys(
        ["issue_key", "status", "labels", "fields.skill_set", "facet.years_experience"]
    )


@pytest.mark.parametrize(
    "key", ["document_title", "content", "fields.Skill Set", "fields.", "tenant_id"]
)
def test_an_unindexed_key_is_rejected_with_the_supported_list(key: str) -> None:
    """An unindexed key is named in the error, which lists the supported keys."""
    with pytest.raises(HarborValidationError, match="unsupported evidence filter") as caught:
        validate_evidence_filter_keys([key])

    assert caught.value.details["unsupported"] == [key]
    assert "issue_key" in str(caught.value)


def _condition(field: str, operator: FilterOperator, value: object) -> VectorFilter:
    return VectorFilter(must=[VectorFilterCondition(field=field, operator=operator, value=value)])


@pytest.mark.parametrize(
    ("operator", "value"),
    [
        pytest.param(FilterOperator.GREATER_THAN_OR_EQUAL, 3, id="range"),
        pytest.param(FilterOperator.EQUALS, 123456, id="equals-number"),
        pytest.param(FilterOperator.EQUALS, True, id="equals-bool"),
        pytest.param(FilterOperator.EQUALS, None, id="equals-nothing"),
        pytest.param(FilterOperator.NOT_EQUALS, 123456, id="not-equals-number"),
        pytest.param(FilterOperator.IN, ["123456", 123457], id="in-with-a-number"),
        pytest.param(FilterOperator.NOT_IN, [123456], id="not-in-numbers"),
    ],
)
def test_an_exact_match_key_takes_text_only(operator: FilterOperator, value: object) -> None:
    """A keyword key refuses what its text never equals, such as a page ID sent as a number."""
    with pytest.raises(HarborValidationError, match="exact-match only") as caught:
        validate_evidence_filter(_condition("page_id", operator, value))

    assert caught.value.details == {"exact_match_only": ["page_id"]}


@pytest.mark.parametrize(
    ("operator", "value"),
    [
        pytest.param(FilterOperator.EQUALS, None, id="nothing"),
        pytest.param(FilterOperator.EQUALS, 2**63, id="beyond-64-bits"),
        pytest.param(FilterOperator.EQUALS, -(2**63) - 1, id="below-64-bits"),
        pytest.param(FilterOperator.EQUALS, 10**400, id="beyond-a-double"),
        pytest.param(FilterOperator.EQUALS, math.nan, id="not-a-number"),
        pytest.param(FilterOperator.GREATER_THAN, 10**400, id="bound-beyond-a-double"),
        pytest.param(FilterOperator.LESS_THAN, math.inf, id="infinite-bound"),
        pytest.param(FilterOperator.IN, [3, 5], id="list-of-numbers"),
    ],
)
def test_a_value_no_source_field_holds_is_refused(operator: FilterOperator, value: object) -> None:
    """A value that matches nothing, or that a backend cannot send, is named, not searched."""
    with pytest.raises(HarborValidationError, match="unsupported value") as caught:
        validate_evidence_filter(_condition("fields.points", operator, value))

    assert caught.value.details == {"unsupported_value": ["fields.points"]}


@pytest.mark.parametrize(
    ("field", "operator", "value"),
    [
        ("page_id", FilterOperator.EQUALS, "123456"),
        ("page_id", FilterOperator.IN, ["123456", "123457"]),
        ("page_id", FilterOperator.EXISTS, False),
        ("fields.points", FilterOperator.EQUALS, 5),
        ("fields.points", FilterOperator.NOT_EQUALS, 3.5),
        ("fields.points", FilterOperator.LESS_THAN, -2.5),
        ("fields.points", FilterOperator.GREATER_THAN_OR_EQUAL, -(2**63)),
        ("fields.points", FilterOperator.LESS_THAN_OR_EQUAL, 2**63 - 1),
        ("fields.remote", FilterOperator.EQUALS, True),
        ("fields.skill_set", FilterOperator.EQUALS, "BE-Java"),
        ("fields.skill_set", FilterOperator.IN, ["BE-Java", "QA"]),
    ],
)
def test_a_value_its_key_can_hold_is_accepted(
    field: str, operator: FilterOperator, value: object
) -> None:
    """Text matches every key, and a source field also takes a number or a bool."""
    validate_evidence_filter(_condition(field, operator, value))


def test_the_filters_schema_is_rendered_from_the_provisioned_indexes() -> None:
    """The schema's key enum is the evidence payload indexes and nothing else."""
    schema = evidence_filters_schema()
    names = schema["propertyNames"]["anyOf"]  # type: ignore[index]

    assert set(names[0]["enum"]) == set(EVIDENCE_PAYLOAD_INDEXES)
    assert "tenant_id" not in names[0]["enum"]
    assert [item["pattern"] for item in names[1:]] == [
        r"^fields\.[a-z0-9][a-z0-9_]{0,127}$",
        r"^facet\.[a-z][a-z0-9_]{0,63}$",
    ]


def test_the_filters_schema_accepts_indexed_and_prefixed_keys_only() -> None:
    """The JSON schema validates indexed and prefixed keys and refuses any other."""
    validator = Draft202012Validator(evidence_filters_schema())

    assert validator.is_valid({"status": "Done", "labels": ["a", "b"]})
    assert validator.is_valid({"fields.years_of_experience": {"gte": 5}})
    assert validator.is_valid({"facet.skill_set": ["BE-Java"]})
    assert not validator.is_valid({"category": "architecture"})
    assert not validator.is_valid({"tenant_id": "ALPHA-5"})


def test_provisioning_indexes_the_tenants_declared_source_fields() -> None:
    """A tenant's declared paths follow the shared and label indexes; other tenants get none."""
    policy = VectorProjectionPolicy(
        dimension=3,
        field_indexes={
            "ALPHA-5": (
                SourceFieldIndex("fields.skill_set"),
                SourceFieldIndex("fields.years_of_experience", numeric=True),
            )
        },
    )

    spec = policy.index("evidence", tenant_id="ALPHA-5")
    other = policy.index("evidence", tenant_id="OTHER")

    assert spec.metadata_indexes[: len(EVIDENCE_PAYLOAD_INDEXES)] == list(EVIDENCE_PAYLOAD_INDEXES)
    shared = [*EVIDENCE_PAYLOAD_INDEXES, *SOURCE_LABEL_INDEXES]
    assert spec.metadata_indexes[len(shared) :] == [
        "fields.skill_set",
        "fields.years_of_experience",
    ]
    assert spec.float_metadata_indexes == ["fields.years_of_experience"]
    assert other.metadata_indexes == shared
