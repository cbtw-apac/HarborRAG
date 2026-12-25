"""Filters fail fast instead of scanning, and identical texts are collapsed.

On a 390k-point tenant an unindexed ``fields.*`` filter ran the full 30 s
request deadline and then failed; an unknown key did the same silently. Both
are refused before any search. And identical short comments, which embed
identically, no longer fill a whole page.
"""

from __future__ import annotations

import pytest

from harborrag_adapters.models.runtime import HarborNoHealthyDeploymentError
from harborrag_core.contracts.errors import HarborUnavailableError, HarborValidationError
from harborrag_core.indexing import VectorFilter, VectorFilterCondition, VectorSearchResult
from harborrag_core.models.errors import (
    HarborEmbedAuthenticationError,
    HarborEmbedConnectionError,
    HarborEmbedRateLimitError,
)
from harborrag_core.schemas.ids import SourceId, TenantId
from harborrag_core.security import AccessContext, AccessScope, ScopeCoverage
from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import (
    FakeChunkReader,
    FakeEmbedClient,
    FakeVectorRepository,
    reader_access,
)
from harborrag_engine.testing.retrieval_fakes import policy as _policy
from harborrag_engine.testing.retrieval_fakes import resources as _resources
from harborrag_runtime.config.graph_build import GraphBuildConfig
from harborrag_runtime.ingestion.field_indexes import declared_field_indexes

pytestmark = pytest.mark.unit

ISSUE = "jira://DEMO/DEMO-116680"


class IndexedVectors(FakeVectorRepository):
    """A backend that reports its payload indexes, as the Qdrant adapter does."""

    def __init__(self, indexed: frozenset[str], later: frozenset[str] | None = None) -> None:
        super().__init__()
        self.indexed = indexed
        self.later = later
        self.refreshes = 0
        self.facets: list[str] = []

    async def indexed_payload_fields(self, index_name, *, refresh=False, context):
        """Return the indexed keys, switching to ``later`` on a refresh."""
        del index_name, context
        if refresh:
            self.refreshes += 1
            if self.later is not None:
                self.indexed = self.later
        return self.indexed

    async def distinct_values(  # noqa: PLR0913 - mirrors the vector port
        self, index_name, field, *, filters=None, limit, access, context
    ):
        """Record the facet field and return the one issue."""
        del index_name, filters, limit, access, context
        self.facets.append(field)
        return (ISSUE,)

    @property
    def queries(self):
        """Every recorded search, dense, sparse and hybrid."""
        return [*self.dense_queries, *self.sparse_queries, *self.hybrid_queries]


class RepeatingVectors(FakeVectorRepository):
    """Three copies of one comment from different issues, then a distinct hit."""

    def _results(self, collection: str) -> list[VectorSearchResult]:
        if "evidence" not in collection:
            return []
        texts = [("Deployment runbook", "same")] * 3 + [("Spring Boot microservices", "other")]
        return [
            VectorSearchResult(
                id=f"point-{index}",
                score=0.9 - index * 0.01,
                raw_score=0.9,
                relevance=0.5,
                payload={
                    "chunk_id": f"chunk-{index}",
                    "document_id": "document-1",
                    "document_version_id": "version-1",
                    "record_kind": "evidence",
                    "chunk_kind": "comment",
                    "connector_type": "jira",
                    "content": text,
                    "content_hash": content_hash,
                    "issue_key": f"DEMO-{index}",
                },
            )
            for index, (text, content_hash) in enumerate(texts)
        ]


def _service(vectors: FakeVectorRepository) -> RuntimeRetrievalService:
    return RuntimeRetrievalService(
        resources=_resources(embed=FakeEmbedClient(), vectors=vectors, chunks=FakeChunkReader()),
        policy=_policy(),
    )


def _skill_set() -> RetrievalOptions:
    return RetrievalOptions(
        filters=VectorFilter(
            must=[VectorFilterCondition(field="fields.skill_set", value="FS-Node-React")]
        )
    )


@pytest.mark.asyncio
async def test_an_unindexed_source_field_fails_before_any_scan():
    """A ``fields.*`` key with no payload index is refused before any facet or search."""
    vectors = IndexedVectors(frozenset({"source_item_id", "fields.position_level"}))

    with pytest.raises(HarborValidationError, match="no payload index") as caught:
        await _service(vectors).retrieve(
            "node developer",
            tenant_id="tenant-1",
            top_k=5,
            options=_skill_set(),
            access=reader_access(),
        )

    assert caught.value.details == {
        "unindexed": ["fields.skill_set"],
        "indexed": ["fields.position_level"],
    }
    # Refreshed once in case an operator added it, then refused without searching.
    assert vectors.refreshes == 1
    assert vectors.facets == []
    assert vectors.queries == []


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_caller_of_one_source_is_not_told_which_fields_are_indexed():
    """The refusal names only the caller's own field when its scope is part of the tenant.

    Mutant killed: the tenant's indexed fields listed to every caller, which shows the
    custom field names of projects the caller may not read.
    """
    vectors = IndexedVectors(frozenset({"source_item_id", "fields.salary_band"}))
    tenant = TenantId("tenant-1")
    scope = AccessScope(
        tenant_id=tenant, coverage=ScopeCoverage.PARTIAL, source_ids=frozenset({SourceId("src_1")})
    )

    with pytest.raises(HarborValidationError, match="no payload index") as caught:
        await _service(vectors).retrieve(
            "node developer",
            tenant_id="tenant-1",
            top_k=5,
            options=_skill_set(),
            access=AccessContext(principal_id="user:usr_one", tenant_id=tenant, scope=scope),
        )

    assert caught.value.details == {"unindexed": ["fields.skill_set"]}
    assert "salary_band" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (HarborEmbedConnectionError("refused by host-1"), HarborUnavailableError),
        (HarborEmbedRateLimitError("limit of host-1"), HarborUnavailableError),
        (HarborNoHealthyDeploymentError("host-1", retryable=True), HarborUnavailableError),
        (HarborEmbedAuthenticationError("bad key"), HarborEmbedAuthenticationError),
    ],
    ids=["down", "rate-limited", "no-healthy-deployment", "bad-key"],
)
async def test_an_embedding_outage_is_an_unavailable_dependency(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, raised: type[Exception]
):
    """Only a failure a later try may not meet is reported as an unavailable dependency.

    Mutants killed: the model's own error passed on, which HTTP answers as an internal error
    that clients do not retry; the router's error, which belongs to no model family, passed
    on once a provider has failed a few times; and a rejected key reported as an outage to
    wait for.
    """
    service = RuntimeRetrievalService(
        resources=_resources(
            embed=(embed := FakeEmbedClient()),
            vectors=FakeVectorRepository(),
            chunks=FakeChunkReader(),
        ),
        policy=_policy(),
    )

    async def fail(*, request: object) -> None:
        raise failure

    monkeypatch.setattr(embed, "aembed", fail)

    with pytest.raises(raised) as caught:
        await service.retrieve("anything", tenant_id="tenant-1", top_k=5, access=reader_access())

    if raised is HarborUnavailableError:
        assert str(caught.value) == "the embedding model is unavailable"


@pytest.mark.asyncio
async def test_an_index_added_since_the_cache_was_filled_is_honoured():
    """An index added after the cache was filled is found on the refresh and used."""
    vectors = IndexedVectors(
        frozenset({"source_item_id"}), later=frozenset({"source_item_id", "fields.skill_set"})
    )

    await _service(vectors).retrieve(
        "node developer",
        tenant_id="tenant-1",
        top_k=5,
        options=_skill_set(),
        access=reader_access(),
    )

    assert vectors.facets == ["source_item_id"]
    assert len(vectors.queries) == 1


@pytest.mark.asyncio
async def test_an_unknown_filter_key_is_refused_before_searching():
    """A filter key that is not indexed is refused before any search."""
    vectors = FakeVectorRepository()

    with pytest.raises(HarborValidationError, match="unsupported evidence filter"):
        await _service(vectors).retrieve(
            "anything",
            tenant_id="tenant-1",
            top_k=5,
            options=RetrievalOptions(
                filters=VectorFilter(
                    must=[VectorFilterCondition(field="document_title", value="Alex Example")]
                )
            ),
            access=reader_access(),
        )

    assert vectors.dense_queries == vectors.hybrid_queries == []


@pytest.mark.asyncio
async def test_identical_texts_are_collapsed_and_counted():
    """Copies of one text are collapsed into the best-ranked one and counted."""
    report = await _service(RepeatingVectors()).retrieve(
        "java developer spring boot", tenant_id="tenant-1", top_k=5, access=reader_access()
    )

    assert [result.text for result in report.results] == [
        "Deployment runbook",
        "Spring Boot microservices",
    ]
    assert report.results[0].id == "chunk-0"
    assert report.results[0].metadata["issue_key"] == "DEMO-0"
    assert report.diagnostics.duplicates_collapsed == 2


def test_declared_facets_become_typed_source_field_indexes():
    """Declared source-field facets become typed payload indexes; standard attributes do not."""
    config = GraphBuildConfig.model_validate(
        {
            "tenants": [
                {
                    "tenant_id": "ALPHA-5",
                    "sources": [
                        {
                            "source_scope_id": "ALPHA-5",
                            "facets": [
                                {"name": "skill_set", "field": "Skill Set"},
                                {
                                    "name": "years",
                                    "field": "Years of experience",
                                    "type": "integer",
                                },
                                # A standard attribute: already indexed at the top level.
                                {"name": "stage", "field": "status"},
                            ],
                        }
                    ],
                },
                {"tenant_id": "DEFAULT"},
            ]
        },
        strict=False,
    )

    declared = declared_field_indexes(config)

    assert set(declared) == {"ALPHA-5"}
    assert [(item.path, item.numeric) for item in declared["ALPHA-5"]] == [
        ("fields.skill_set", False),
        ("fields.years_of_experience", True),
    ]
