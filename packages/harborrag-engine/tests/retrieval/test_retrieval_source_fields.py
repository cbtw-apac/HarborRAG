"""A ``fields.*`` filter reaches an issue's attachments through the issue.

The typed custom fields live on the Jira issue; the runbook attached to it is a
document of its own and carries none of them. Retrieval resolves the filter to
the matching issues, then searches their evidence and their attachments'.
"""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.retrieval.service.source_fields import SourceFieldTrace, split_field_filters
from harborrag_engine.testing.retrieval_fakes import (
    FakeChunkReader,
    FakeEmbedClient,
    FakeVectorRepository,
    reader_access,
)
from harborrag_engine.testing.retrieval_fakes import policy as _policy
from harborrag_engine.testing.retrieval_fakes import resources as _resources

pytestmark = pytest.mark.unit

ISSUE = "jira://DEMO/DEMO-116680"


class TracingVectors(FakeVectorRepository):
    """The fake vector store, whose ``fields.*`` trace finds ``items`` and records each facet."""

    def __init__(self, items: tuple[str, ...]) -> None:
        super().__init__()
        self.items = items
        self.facets: list[tuple[str, str, VectorFilter | None, int]] = []

    async def distinct_values(  # noqa: PLR0913 - mirrors the vector port
        self, index_name, field, *, filters=None, limit, access, context
    ):
        """Record the facet request and return the traced items."""
        del access, context
        self.facets.append((index_name, field, filters, limit))
        return self.items

    @property
    def queries(self):
        """Every recorded search, dense, sparse and hybrid."""
        return [*self.dense_queries, *self.sparse_queries, *self.hybrid_queries]


def _service(vectors: TracingVectors) -> RuntimeRetrievalService:
    """Build a retrieval service over ``vectors``."""
    return RuntimeRetrievalService(
        resources=_resources(embed=FakeEmbedClient(), vectors=vectors, chunks=FakeChunkReader()),
        policy=_policy(),
    )


def _filters() -> VectorFilter:
    """Return two ``fields.*`` conditions and one plain payload condition."""
    return VectorFilter(
        must=[
            VectorFilterCondition(field="fields.skill_set", value="Data Engineering"),
            VectorFilterCondition(
                field="fields.years_of_experience",
                operator=FilterOperator.GREATER_THAN_OR_EQUAL,
                value=3,
            ),
            VectorFilterCondition(field="project_key", value="DEMO"),
        ]
    )


@pytest.mark.asyncio
async def test_the_fields_filter_selects_issues_then_searches_them_and_their_attachments():
    """Step one: which issues have those field values -- by their own fields only.

    Step two: their evidence, or evidence attached to them; other conditions still hold.
    """
    vectors = TracingVectors((ISSUE,))

    await _service(vectors).retrieve(
        "kubernetes streaming pipelines",
        tenant_id="tenant-1",
        top_k=5,
        options=RetrievalOptions(filters=_filters()),
        access=reader_access(),
    )

    [(index, field, resolved, _)] = vectors.facets
    assert (index, field) == ("evidence", "source_item_id")
    assert resolved is not None
    assert {c.field for c in resolved.must} == {"fields.skill_set", "fields.years_of_experience"}
    [(query, _)] = vectors.queries
    assert {(c.field, tuple(c.value)) for c in query.filters.should} == {
        ("source_item_id", (ISSUE,)),
        ("parent_source_item_id", (ISSUE,)),
    }
    assert [c.field for c in query.filters.must] == ["project_key"]


@pytest.mark.asyncio
async def test_no_matching_issue_returns_nothing_without_searching():
    """When no issue matches the fields, nothing is searched and nothing returns."""
    vectors = TracingVectors(())

    report = await _service(vectors).retrieve(
        "anything",
        tenant_id="tenant-1",
        top_k=5,
        options=RetrievalOptions(filters=_filters()),
        access=reader_access(),
    )

    assert report.results == ()
    assert vectors.queries == []


@pytest.mark.asyncio
async def test_a_filter_matching_too_many_issues_asks_to_be_narrowed():
    """More matching issues than the trace limit asks the caller to narrow the filter."""
    vectors = TracingVectors(tuple(f"jira://DEMO/DEMO-{index}" for index in range(10_001)))

    with pytest.raises(HarborValidationError, match="narrow"):
        await _service(vectors).retrieve(
            "anything",
            tenant_id="tenant-1",
            top_k=5,
            options=RetrievalOptions(filters=_filters()),
            access=reader_access(),
        )


@pytest.mark.asyncio
async def test_without_a_fields_filter_nothing_is_traced():
    """A filter without ``fields.*`` keys traces nothing and adds no alternatives."""
    vectors = TracingVectors((ISSUE,))
    only_project = VectorFilter(must=[VectorFilterCondition(field="project_key", value="DEMO")])

    await _service(vectors).retrieve(
        "anything",
        tenant_id="tenant-1",
        top_k=5,
        options=RetrievalOptions(filters=only_project),
        access=reader_access(),
    )

    assert vectors.facets == []
    [(query, _)] = vectors.queries
    assert query.filters.should == []


def test_split_keeps_each_condition_in_its_clause():
    """Splitting keeps each condition in its own clause."""
    mixed = VectorFilter(
        must=[
            VectorFilterCondition(field="fields.skill_set", value="Data Engineering"),
            VectorFilterCondition(field="issue_key", value="DEMO-1"),
        ],
        must_not=[VectorFilterCondition(field="fields.currency", value="EUR")],
    )

    fields, rest = split_field_filters(mixed)

    assert fields is not None and rest is not None
    assert [c.field for c in fields.must] == ["fields.skill_set"]
    assert [c.field for c in fields.must_not] == ["fields.currency"]
    assert [c.field for c in rest.must] == ["issue_key"]
    assert split_field_filters(None) == (None, None)


def test_the_trace_refuses_to_loosen_a_callers_alternatives():
    """A fields filter with the caller's own alternatives is refused, not loosened."""
    alternatives = VectorFilter(should=[VectorFilterCondition(field="status", value="Open")])

    with pytest.raises(HarborValidationError, match="alternative"):
        SourceFieldTrace.scope((ISSUE,), alternatives)
