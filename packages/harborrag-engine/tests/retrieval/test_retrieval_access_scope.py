"""Retrieval searches only within the caller's scope, and refuses what it cannot scope."""

from __future__ import annotations

import inspect
from dataclasses import replace

import pytest

from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAccessFilterRequiredError,
    HarborCapabilityError,
)
from harborrag_core.contracts.reader import EntityFindRequest
from harborrag_core.indexing import (
    FilterOperator,
    VectorAccess,
    VectorFilter,
    VectorFilterCondition,
)
from harborrag_core.ingestion import SparseEncoderProfile, SparseEncoding
from harborrag_core.schemas.ids import ProjectId, TenantId
from harborrag_core.security import AccessContext, AccessScope, ScopeCoverage
from harborrag_core.storage import StorageOperationContext
from harborrag_core.topology.derived import ContextualIndexProfile
from harborrag_core.topology.search import RetrievalMode
from harborrag_engine.ingestion import BM25SparseEncoder
from harborrag_engine.retrieval import RetrievalLane
from harborrag_engine.retrieval.access_guards import caller_scope
from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.retrieval.service.entity_summary import EntitySummarySearch
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import (
    GRAPH_SEARCH_CLOSED_REASON,
    FakeEmbedClient,
    FakeGraphRepository,
    FakeVectorRepository,
    policy,
    reader_access,
    resources,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("tenant-1")
ISSUE = "jira://DEMO/DEMO-1"
PROJECT_SCOPE = AccessScope(
    tenant_id=TENANT,
    coverage=ScopeCoverage.PARTIAL,
    project_ids=frozenset({ProjectId("prj_test")}),
)
FIELDS_FILTER = VectorFilter(
    must=[VectorFilterCondition(field="fields.skill_set", value="Data Engineering")]
)


class TracingVectors(FakeVectorRepository):
    """The fake vector store, whose ``fields.*`` trace finds one issue."""

    async def distinct_values(  # noqa: PLR0913 - mirrors the vector port
        self,
        index_name: str,
        field: str,
        *,
        filters: VectorFilter | None = None,
        limit: int,
        access: VectorAccess,
        context: object,
    ) -> tuple[str, ...]:
        """Check and record the read like the fake, then return the one issue."""
        await super().distinct_values(
            index_name, field, filters=filters, limit=limit, access=access, context=context
        )
        return (ISSUE,)


class RecordingSparseEncoder:
    """The BM25 query encoder, recording every query it encodes.

    Args:
        encoded: List that receives each encoded query text.
    """

    def __init__(self, encoded: list[str]) -> None:
        self._encoded = encoded
        self._encoder = BM25SparseEncoder(SparseEncoderProfile(profile_id="bm25-v1"))

    def encode_query(self, text: str) -> SparseEncoding:
        """Record ``text`` and return its BM25 encoding."""
        self._encoded.append(text)
        return self._encoder.encode_query(text)


class RecordingEntities:
    """An entity lane that records every expansion asked of it.

    Attributes:
        calls: Number of ``expand`` calls.
    """

    calls: int

    def __init__(self) -> None:
        self.calls = 0

    async def expand(
        self, candidates: tuple[object, ...], *args: object, **kwargs: object
    ) -> object:
        """Record the call and hand the candidates back unchanged."""
        del args, kwargs
        self.calls += 1
        return candidates


def _service(
    vectors: FakeVectorRepository,
    *,
    embed: FakeEmbedClient | None = None,
    encoded: list[str] | None = None,
    graph: FakeGraphRepository | None = None,
) -> RuntimeRetrievalService:
    """Build a retrieval service over the fakes, recording sparse encodings into ``encoded``."""
    built = resources(embed=embed, vectors=vectors, graph=graph)
    if encoded is not None:
        built = replace(built, sparse_encoder=RecordingSparseEncoder(encoded))
    return RuntimeRetrievalService(resources=built, policy=policy())


def _access(scope: AccessScope | None) -> AccessContext:
    """Return a reader's access to ``tenant-1`` with ``scope``."""
    return AccessContext(principal_id="user:usr_x", tenant_id=TENANT, scope=scope)


def _vector_calls(vectors: FakeVectorRepository) -> list[object]:
    """Return every recorded search and access of ``vectors``."""
    return [
        *vectors.dense_queries,
        *vectors.sparse_queries,
        *vectors.hybrid_queries,
        *vectors.accesses,
    ]


def test_retrieve_access_is_required_without_default() -> None:
    """``retrieve`` has no default for ``access``, so a caller cannot leave its scope out.

    Mutant killed: ``access: AccessContext | None = None`` restored together with the system
    branch, which would be a whole-tenant search for any caller that leaves ``access`` out.
    """
    parameter = inspect.signature(RuntimeRetrievalService.retrieve).parameters["access"]

    assert parameter.default is inspect.Parameter.empty


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lane", "filters", "calls"),
    [
        pytest.param(RetrievalLane.DENSE, None, 1, id="dense"),
        pytest.param(RetrievalLane.SPARSE, None, 1, id="sparse"),
        pytest.param(RetrievalLane.HYBRID, None, 1, id="hybrid"),
        pytest.param(RetrievalLane.HYBRID, FIELDS_FILTER, 2, id="fields_trace"),
    ],
)
async def test_retrieve_passes_the_scope_to_every_vector_call(
    lane: RetrievalLane, filters: VectorFilter | None, calls: int
) -> None:
    """Every vector read of a lane, the ``fields.*`` trace included, carries the caller's scope.

    The scope is a partial one, so neither a whole-tenant scope nor a system read passes.

    Mutant killed: one lane passes ``SystemIndexRead`` or the unnarrowed scope.
    """
    vectors = TracingVectors()

    report = await _service(vectors).retrieve(
        "data pipelines",
        tenant_id="tenant-1",
        access=_access(PROJECT_SCOPE),
        options=RetrievalOptions(lane=lane, filters=filters),
    )

    assert [result.id for result in report.results] == ["chunk-1"]
    assert vectors.accesses == [PROJECT_SCOPE] * calls


@pytest.mark.asyncio
async def test_retrieve_with_nothing_scope_makes_no_embedding_and_no_vector_call() -> None:
    """A scope that reaches nothing returns the empty report before any encoder or store.

    Mutants killed: no short-circuit; the short-circuit placed after embedding.
    """
    embed, vectors, encoded = FakeEmbedClient(), FakeVectorRepository(), []

    report = await _service(vectors, embed=embed, encoded=encoded).retrieve(
        "salary bands", tenant_id="tenant-1", top_k=4, access=_access(AccessScope.nothing(TENANT))
    )

    assert embed.requests == []
    assert encoded == []
    assert _vector_calls(vectors) == []
    assert report.results == ()
    assert report.diagnostics.candidate_hits == 0
    assert (report.diagnostics.short_by, report.diagnostics.search_window) == (4, 0)


@pytest.mark.asyncio
async def test_retrieve_without_scope_returns_empty_not_error() -> None:
    """A caller with no scope gets the empty report, not an error.

    Mutant killed: ``None`` passed to the adapter, which raises
    ``HarborAccessFilterRequiredError`` and becomes a 500.
    """
    embed, vectors = FakeEmbedClient(), FakeVectorRepository()

    report = await _service(vectors, embed=embed).retrieve(
        "salary bands", tenant_id="tenant-1", access=_access(None)
    )

    assert report.results == ()
    assert report.diagnostics.candidate_hits == 0
    assert embed.requests == []
    assert _vector_calls(vectors) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        pytest.param(RetrievalOptions(mode=RetrievalMode.LOCAL_SEMANTIC), id="local_semantic"),
        pytest.param(RetrievalOptions(observe_graph=True), id="observe_graph"),
        pytest.param(
            RetrievalOptions(
                filters=VectorFilter(
                    must=[VectorFilterCondition(field="facet.stage", value="round 2")]
                )
            ),
            id="facet_filter",
        ),
        pytest.param(
            RetrievalOptions(
                filters=VectorFilter(
                    should=[VectorFilterCondition(field="facet.stage", value="round 2")]
                )
            ),
            id="facet_filter_in_should",
        ),
        pytest.param(
            RetrievalOptions(
                filters=VectorFilter(
                    must_not=[
                        VectorFilterCondition(
                            field="facet.stage", operator=FilterOperator.IN, value=["round 2"]
                        )
                    ]
                )
            ),
            id="facet_filter_in_must_not",
        ),
    ],
)
async def test_retrieve_refuses_graph_options_before_any_store(options: RetrievalOptions) -> None:
    """A graph mode, graph observation or a ``facet.*`` filter is refused before any read.

    Mutant killed: the refusal placed after the search.
    """
    embed, vectors, graph, encoded = (
        FakeEmbedClient(),
        FakeVectorRepository(),
        FakeGraphRepository(),
        [],
    )
    service = _service(vectors, embed=embed, encoded=encoded, graph=graph)

    with pytest.raises(GraphSearchClosedError, match="graph search is closed"):
        await service.retrieve(
            "who reviews round 2", tenant_id="tenant-1", access=reader_access(), options=options
        )

    assert embed.requests == []
    assert encoded == []
    assert _vector_calls(vectors) == []
    assert graph.queries == []


@pytest.mark.asyncio
async def test_retrieve_never_calls_the_entity_lane() -> None:
    """A configured entity lane is not asked to expand the candidates.

    Mutant killed: the lane left on.
    """
    entities = RecordingEntities()
    service = RuntimeRetrievalService(
        resources=replace(resources(), entity_summary_search=entities),  # type: ignore[arg-type]  # recording double
        policy=policy(),
    )

    report = await service.retrieve("timeouts", tenant_id="tenant-1", access=reader_access())

    assert [result.id for result in report.results] == ["chunk-1"]
    assert entities.calls == 0


class EntityIndexVectors:
    """The entity index as the entity lane reads it, recording every store call.

    Attributes:
        calls: The name of each store call, in order.
    """

    calls: list[str]

    def __init__(self) -> None:
        self.calls = []

    async def index_exists(self, name: str, *, context: object) -> bool:
        """Record the call and report the entity index as present."""
        del name, context
        self.calls.append("index_exists")
        return True

    async def search(self, query: object, *, access: object, context: object) -> list[object]:
        """Record the call and find no entity."""
        del query, access, context
        self.calls.append("search")
        return []


def _entity_service(embed: FakeEmbedClient, index: EntityIndexVectors) -> RuntimeRetrievalService:
    """Build a retrieval service whose entity lane reads ``index``."""
    entities = EntitySummarySearch(
        object(),  # type: ignore[arg-type]  # the authority is never reached here
        index,  # type: ignore[arg-type]  # recording double of the entity index reads
        ContextualIndexProfile(model="embed", dimension=3, deployment_revision="r1"),
    )
    return RuntimeRetrievalService(
        resources=replace(
            resources(embed=embed),
            entity_summary_search=entities,
            summary_repository=object(),  # type: ignore[arg-type]  # never reached here
        ),
        policy=policy(),
    )


@pytest.mark.xfail(raises=GraphSearchClosedError, strict=True, reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(None, id="no_scope"),
        pytest.param(AccessScope.nothing(TENANT), id="nothing"),
    ],
)
async def test_find_entities_without_a_readable_scope_makes_no_embedding_and_no_store_call(
    scope: AccessScope | None,
) -> None:
    """A caller whose scope is absent or reaches nothing gets the empty answer, and no read.

    The entity index is not even asked whether it exists, so the answer says nothing about it.

    Mutants killed: no short-circuit in ``find_entities``; the short-circuit placed after the
    query embedding.
    """
    embed, index = FakeEmbedClient(), EntityIndexVectors()

    response = await _entity_service(embed, index).find_entities(
        EntityFindRequest(access=_access(scope), query="who reviews round 2")
    )

    assert (response.matches, response.reasons, response.truncated) == ((), (), False)
    assert embed.requests == []
    assert index.calls == []


@pytest.mark.xfail(raises=GraphSearchClosedError, strict=True, reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_only_a_caller_with_a_readable_scope_learns_that_no_entity_index_exists() -> None:
    """Without an entity index, a caller that reaches nothing still gets the empty answer.

    Mutant killed: the index checked before the scope, which tells any caller whether the
    deployment has one.
    """
    service = RuntimeRetrievalService(resources=resources(), policy=policy())

    response = await service.find_entities(
        EntityFindRequest(access=_access(None), query="who reviews round 2")
    )

    assert response.matches == ()
    with pytest.raises(HarborCapabilityError):
        await service.find_entities(
            EntityFindRequest(access=reader_access(), query="who reviews round 2")
        )


@pytest.mark.xfail(raises=GraphSearchClosedError, strict=True, reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_find_entities_with_a_reader_scope_reads_the_entity_index() -> None:
    """A reader's scope embeds the query and reads the entity index.

    Mutant killed: a recording double that records nothing, which would pass the test above.
    """
    embed, index = FakeEmbedClient(), EntityIndexVectors()

    await _entity_service(embed, index).find_entities(
        EntityFindRequest(access=reader_access(), query="who reviews round 2")
    )

    assert len(embed.requests) == 1
    assert index.calls == ["index_exists", "search"]


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(None, id="no_scope"),
        pytest.param(AccessScope.nothing(TENANT), id="nothing"),
    ],
)
def test_caller_scope_refuses_an_absent_or_nothing_scope(scope: AccessScope | None) -> None:
    """A lane's read refuses a caller with no scope, or one that reaches nothing.

    Mutant killed: ``caller_scope`` accepting a NOTHING scope, which lets a caller with no
    grants reach a store.
    """
    with pytest.raises(HarborAccessFilterRequiredError):
        caller_scope(StorageOperationContext.for_access(_access(scope)))


def test_caller_scope_returns_a_readable_scope() -> None:
    """A scope that reaches part of the tenant is handed to the read unchanged."""
    context = StorageOperationContext.for_access(_access(PROJECT_SCOPE))

    assert caller_scope(context) == PROJECT_SCOPE
