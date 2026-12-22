"""``AppService`` searches, and reads evidence by ID, only within what the caller may read.

The service runs over the canary search world: the real retrieval engine on an embedded
Qdrant loaded from the canary corpus. Each test names the mutant it kills.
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
            retrieval_runtime=lambda _settings: runtime,  # type: ignore[arg-type, return-value]  # a FakeRuntime stands in for the SDK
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
