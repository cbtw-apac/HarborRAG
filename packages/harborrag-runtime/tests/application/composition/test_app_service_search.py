"""``AppService`` searches, and reads evidence by ID, only within what the caller may read.

The service runs over the canary search world: the real retrieval engine on an embedded
Qdrant loaded from the canary corpus. The use case checks the tenant itself, so a caller
that reaches it without the API's key check still reads no other tenant. Each test names
the mutant it kills.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.contracts.reader import RetrievalLane
from harborrag_core.schemas.ids import ProjectId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_document_id,
)
from harborrag_runtime.application.composition.factories import AppServiceFactories
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.application.search import SearchQuery
from harborrag_runtime.testing.acl_world import (
    CanarySearchWorld,
    canary_chunk_id,
    canary_search_world,
)
from harborrag_runtime.testing.chat_fakes import FakeChatFacade

from ..application_fixtures import FakeComposition

pytestmark = [
    pytest.mark.graybox,
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]


TENANT_B_SOURCES = frozenset(
    source.key
    for source in CANARY_CORPUS.sources
    for project in CANARY_CORPUS.projects
    if source.project_key == project.key and project.tenant_id == TENANT_B
)
"""The sources of TENANT-B's projects."""
TENANT_B_CANARIES = frozenset(
    source.canary for source in CANARY_CORPUS.sources if source.key in TENANT_B_SOURCES
)
"""Tokens found only in TENANT-B's documents."""


@pytest_asyncio.fixture
async def world() -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on an embedded Qdrant."""
    async with canary_search_world() as opened:
        yield opened


def _service(world: CanarySearchWorld) -> AppService:
    """Return an application service whose runtime searches ``world``."""
    runtime = world.runtime(FakeChatFacade())
    return AppService(
        FakeComposition({"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: runtime,  # type: ignore[arg-type, return-value]  # a FakeRuntime stands in for the SDK
        ),
    )


def _query(text: str, narrowing: Narrowing | None = None) -> SearchQuery:
    """Return a hybrid search for ``text`` with room for every passage in one scope."""
    return SearchQuery(
        query=text,
        narrowing=narrowing or Narrowing(),
        filters={},
        top_k=20,
        lane=RetrievalLane.HYBRID,
    )


async def test_app_service_search_returns_only_the_callers_scope(
    world: CanarySearchWorld,
) -> None:
    """hr.user's search through the application service finds the EMPLOYEES and RECRUITING documents only.

    Mutant killed: the application service composed without its search runtime.
    """
    caller = await world.caller("hr.user")

    response = await _service(world).search(
        caller, tenant_id=TENANT_A, query=_query("CANARY-EMPLOYEES")
    )

    assert {str(result.metadata["document_id"]) for result in response.results} == {
        str(canary_document_id(document))
        for document in CANARY_CORPUS.documents
        if document.source_key in {"employees", "recruiting"}
    }


async def test_app_service_search_refuses_a_project_outside_the_grants(
    world: CanarySearchWorld,
) -> None:
    """Naming a project hr.user's grants miss is not found, before any Qdrant call.

    Mutant killed: the query's narrowing left out of the access check, which searches
    hr.user's whole scope instead.
    """
    caller = await world.caller("hr.user")
    narrowing = Narrowing(project_ids=frozenset({ProjectId(PROJECT_INTERNAL)}))

    with pytest.raises(HarborNotFoundError) as refused:
        await _service(world).search(
            caller, tenant_id=TENANT_A, query=_query("CANARY-ARCH", narrowing)
        )

    assert str(refused.value) == "not found"
    assert world.raw_calls == []


def _employees_canary_chunk() -> str:
    """Return the chunk ID of the active version of the EMPLOYEES source's canary document."""
    document = next(
        document
        for document in CANARY_CORPUS.documents
        if document.source_key == "employees" and document.name == CANARY_DOCUMENT_NAME
    )
    return canary_chunk_id(document, document.superseded_versions + 1)


async def test_app_service_reads_evidence_the_caller_may_read(world: CanarySearchWorld) -> None:
    """hr.user reads the EMPLOYEES canary chunk by ID through the application service.

    Mutant killed: the availability check inverted, which refuses every chunk.
    """
    caller = await world.caller("hr.user")

    item = await _service(world).read_evidence(
        caller, tenant_id=TENANT_A, evidence_id=_employees_canary_chunk()
    )

    assert item.availability == "available"
    assert item.chunk_id == _employees_canary_chunk()
    assert "CANARY-EMPLOYEES" in (item.text or "")


@pytest.mark.parametrize(
    "evidence_id", [_employees_canary_chunk(), "chk_random"], ids=["employees", "random"]
)
async def test_app_service_evidence_outside_the_grants_is_not_found(
    world: CanarySearchWorld, evidence_id: str
) -> None:
    """eng.user reading the EMPLOYEES chunk, or any unknown ID, gets the one not-found error.

    Mutant killed: an unavailable item returned instead of refused, which a transport
    would show as an empty passage.
    """
    caller = await world.caller("eng.user")

    with pytest.raises(HarborNotFoundError) as refused:
        await _service(world).read_evidence(caller, tenant_id=TENANT_A, evidence_id=evidence_id)

    assert str(refused.value) == "not found"


def _tenant_b_chunk() -> str:
    """Return the chunk ID of the active version of a TENANT-B document."""
    document = next(
        document for document in CANARY_CORPUS.documents if document.source_key in TENANT_B_SOURCES
    )
    return canary_chunk_id(document, document.superseded_versions + 1)


def _forget_reads(world: CanarySearchWorld) -> None:
    """Clear the world's record of Qdrant reads and query embeddings."""
    world.raw_calls.clear()
    world.embed_requests.clear()


async def test_app_service_search_refuses_a_tenant_outside_the_grants(
    world: CanarySearchWorld,
) -> None:
    """acl.admin, who reads the whole of TENANT-A, naming TENANT-B is not found before any read.

    tenantb.user's same search finds TENANT-B's canary, so the data and the counters are live.
    acl.admin's scope covers a whole tenant, so a scope moved to TENANT-B would read it.

    Mutants killed: the use case authorizing with no tenant and taking the requested one
    unchecked, which embeds the query before the vector store refuses the mismatched
    scope; the same with the caller's scope moved to the requested tenant, which returns
    TENANT-B passages to a TENANT-A admin.
    """
    service = _service(world)
    query = _query(" ".join(sorted(TENANT_B_CANARIES)))
    owner = await world.caller("tenantb.user")
    found = await service.search(owner, tenant_id=TENANT_B, query=query)
    assert {
        token for token in TENANT_B_CANARIES for result in found.results if token in result.text
    }
    assert world.raw_calls and world.embed_requests
    _forget_reads(world)
    admin = await world.caller("acl.admin")

    with pytest.raises(HarborNotFoundError) as refused:
        await service.search(admin, tenant_id=TENANT_B, query=query)

    assert str(refused.value) == "not found"
    assert world.raw_calls == []
    assert world.embed_requests == []


async def test_app_service_evidence_in_a_tenant_outside_the_grants_is_not_found(
    world: CanarySearchWorld,
) -> None:
    """acl.admin reading a TENANT-B chunk by ID in TENANT-B is not found before any read.

    tenantb.user reads the same chunk, so the chunk exists and the read is recorded.

    Mutants killed: ``read_evidence`` authorizing with no tenant and taking the requested
    one unchecked; the same with the caller's scope moved to the requested tenant, which
    hands a TENANT-A admin the TENANT-B passage.
    """
    service = _service(world)
    owner = await world.caller("tenantb.user")
    item = await service.read_evidence(owner, tenant_id=TENANT_B, evidence_id=_tenant_b_chunk())
    assert item.availability == "available"
    assert world.raw_calls
    _forget_reads(world)
    admin = await world.caller("acl.admin")

    with pytest.raises(HarborNotFoundError) as refused:
        await service.read_evidence(admin, tenant_id=TENANT_B, evidence_id=_tenant_b_chunk())

    assert str(refused.value) == "not found"
    assert world.raw_calls == []
    assert world.embed_requests == []
