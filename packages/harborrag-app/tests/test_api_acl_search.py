"""``POST /v1/search`` searches as the presented key and returns nothing outside its grants.

The app runs in the test's own event loop over the canary search world: the real retrieval
engine over an embedded Qdrant loaded from the canary corpus, with the world's permission
store behind both the key check and the final check. Every search test also asserts that
no ``never_find`` canary of its key appears in the response. Each security test names the
mutant it kills.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import pytest_asyncio
from app_test_access import NOT_FOUND, bearer, canary_admin, canary_client, envelope
from app_test_fixtures import MockAppService
from httpx import AsyncClient, Response

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.capacity_scope import CapacityScope
from harborrag_app.api.settings import ApiSettings
from harborrag_app.cli.registry import HTTP_ONLY
from harborrag_app.operations.contract import OPERATIONS, RouteAccess, RouteClass
from harborrag_app.operations.local.search import CONNECTION_FILTER_REFUSED, SearchOps
from harborrag_core.security.access_rules import Action
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    CanaryDocument,
    ExpectedAccess,
    canary_document_id,
    canary_source_id,
    canary_version_id,
)
from harborrag_engine.security import DropReason
from harborrag_runtime.testing.acl_world import (
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_search_world,
)

pytestmark = [
    pytest.mark.graybox,
    pytest.mark.acl,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

SEARCH_PATH = "/v1/search"
CHAT_PATH = "/v1/chat/completions"
SESSIONS_PATH = "/v1/chat/sessions"
CHAT_QUESTION = "CANARY-EMPLOYEES CANARY-TECH CANARY-ARCH"
"""Names a canary every key may not read next to the ones ``eng.user`` may."""
CITE_THREE = "Three notes [1] [2] [3]"
"""An answer of the fake chat model that cites the first three passages it was given.

Without passages the invented markers are dropped and the words are left.
"""
ALL_CANARIES = frozenset(source.canary for source in CANARY_CORPUS.sources)
RANDOM_PROJECT = "prj_random"
"""A project ID that no tenant has."""
CONNECTION_REF = "canary-project-a/employees-tickets"
"""A connection ref of the shape ``project_id/connection_id`` that chat filters accept."""
ERROR_REF = {"$ref": "#/components/schemas/Error"}
NAMES_ERRORS_MUST_NOT_HOLD = frozenset(
    {
        *(tenant.tenant_id for tenant in CANARY_CORPUS.tenants),
        *(project.key for project in CANARY_CORPUS.projects),
        *(project.display_name for project in CANARY_CORPUS.projects),
        *(str(canary_source_id(source.key)) for source in CANARY_CORPUS.sources),
        RANDOM_PROJECT,
        "TENANT-B",
    }
)
"""Every tenant, project and source a search error could name."""
IDENTITY_FIELDS: dict[str, Callable[[CanarySearchWorld], str]] = {
    "user_id": lambda world: str(world.store.user_id("acl.admin")),
    "group_id": lambda world: str(world.store.group_id("ACL-Admins")),
    "as_principal": lambda world: f"user:{world.store.user_id('acl.admin')}",
    "tenant_id": lambda world: TENANT_B,
}
"""Body fields that would name another caller or tenant, with the value a caller would send."""


@pytest_asyncio.fixture
async def world() -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on an embedded Qdrant."""
    async with canary_search_world() as opened:
        yield opened


@pytest.fixture
def service() -> MockAppService:
    """Return the app service the client serves; its fake chat model records each prompt."""
    return MockAppService()


@pytest_asyncio.fixture
async def client(world: CanarySearchWorld, service: MockAppService) -> AsyncIterator[AsyncClient]:
    """Yield a client of the app started over ``world``."""
    async with canary_client(world, service, admin=canary_admin(world)) as opened:
        yield opened


def _expected(key_name: str) -> ExpectedAccess:
    """Return what the key must and must not find."""
    return next(expected for expected in CANARY_CORPUS.expected if expected.key_name == key_name)


def _documents_of(*source_keys: str) -> set[str]:
    """Return the document ID of every corpus document in the given sources."""
    return {
        str(canary_document_id(document))
        for document in CANARY_CORPUS.documents
        if document.source_key in source_keys
    }


def _canary_document(source_key: str) -> CanaryDocument:
    """Return the canary document of a source."""
    return next(
        document
        for document in CANARY_CORPUS.documents
        if document.source_key == source_key and document.name == CANARY_DOCUMENT_NAME
    )


async def _search(
    client: AsyncClient, world: CanarySearchWorld, key_name: str, body: dict[str, Any]
) -> Response:
    """Send ``body`` to ``POST /v1/search`` with the corpus key ``key_name``."""
    return await client.post(SEARCH_PATH, json=body, headers=bearer(world.keys[key_name]))


def _items(response: Response) -> list[dict[str, Any]]:
    """Return the hits of a successful search."""
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    items: list[dict[str, Any]] = response.json()["items"]
    return items


def _found_canaries(response: Response) -> set[str]:
    """Return every corpus canary token the response holds."""
    return {token for token in ALL_CANARIES if token in response.text}


def _assert_no_leak(response: Response, key_name: str) -> None:
    """Assert that no canary the key must never find, and no stale version, is in ``response``."""
    leaked = {token for token in _expected(key_name).never_find if token in response.text}
    assert leaked == set()
    assert STALE_EMPLOYEES_TOKEN not in response.text


@pytest.mark.asyncio
async def test_search_eng_user_finds_only_technical_docs(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """eng.user finds the technical source and the internal engineering project only.

    Mutant killed: the search run on the whole tenant instead of the checked scope, which
    returns the EMPLOYEES, RECRUITING and NOGRANT canaries.
    """
    response = await _search(client, world, "eng.user", {"query": "CANARY-TECH"})

    items = _items(response)
    assert {item["document_id"] for item in items} == _documents_of("tech", "arch")
    assert _found_canaries(response) == _expected("eng.user").must_find
    _assert_no_leak(response, "eng.user")


@pytest.mark.asyncio
async def test_search_hr_user_finds_only_employees_and_recruiting(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """hr.user finds the EMPLOYEES and RECRUITING sources only, each hit cited by its document.

    Mutant killed: the search run on the whole tenant instead of the checked scope.
    """
    response = await _search(client, world, "hr.user", {"query": "CANARY-EMPLOYEES", "top_k": 20})

    items = _items(response)
    assert {item["document_id"] for item in items} == _documents_of("employees", "recruiting")
    assert _found_canaries(response) == _expected("hr.user").must_find
    employees_canary = next(item for item in items if "CANARY-EMPLOYEES" in item["text"])
    assert employees_canary["citation"] == {
        "title": CANARY_DOCUMENT_NAME,
        "locator": {"uri": f"https://docs.example.test/employees/{CANARY_DOCUMENT_NAME}"},
    }
    assert employees_canary["document_version_id"] == str(
        canary_version_id(_canary_document("employees"), 2)
    )
    _assert_no_leak(response, "hr.user")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "project_id",
    [PROJECT_INTERNAL, PROJECT_B, RANDOM_PROJECT],
    ids=["internal_eng", "tenantb_project", "random_project"],
)
async def test_bypass_search_narrowing_outside_grants_is_identical_404(
    client: AsyncClient, world: CanarySearchWorld, project_id: str
) -> None:
    """A project outside hr.user's grants, in another tenant or unknown answers one 404.

    The refusal comes before any work a caller could time: no query embedding and no
    Qdrant call.

    Mutants killed: the narrowing ignored, which answers 200; a message that differs per
    cause, such as one for a project the caller's grants miss; the query embedded before
    ``check_request``.
    """
    response = await _search(
        client, world, "hr.user", {"query": "CANARY-ARCH", "project_ids": [project_id]}
    )

    assert response.status_code == 404
    assert envelope(response) == NOT_FOUND
    assert "canary-internal-eng" not in response.text
    assert "TENANT-B" not in response.text
    assert RANDOM_PROJECT not in response.text
    assert world.raw_calls == []
    assert world.embed_requests == []
    _assert_no_leak(response, "hr.user")


@pytest.mark.asyncio
async def test_bypass_search_permission_store_down_is_503_no_results(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """An unreadable permission store answers 503 with no hits, never an empty 200.

    The first search warms the key check's cache, so the next two get past it. Without a
    narrowing the final check fails after Qdrant answered; with one, finding the named
    source fails before any Qdrant call.

    Mutant killed: an unavailable store answered as an empty 200.
    """
    warm = await _search(client, world, "hr.user", {"query": "CANARY-RECRUITING"})
    assert warm.status_code == 200
    world.store.fail = True
    searched_before = len(world.raw_calls)

    final_check_down = await _search(client, world, "hr.user", {"query": "CANARY-RECRUITING"})
    searched_after_final_check = len(world.raw_calls)
    locate_down = await _search(
        client,
        world,
        "hr.user",
        {"query": "CANARY-RECRUITING", "source_ids": [str(canary_source_id("recruiting"))]},
    )

    for response in (final_check_down, locate_down):
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "dependency_unavailable"
        assert "items" not in response.json()
        _assert_no_leak(response, "hr.user")
    assert searched_after_final_check > searched_before
    assert len(world.raw_calls) == searched_after_final_check


class _RecordingLimiter:
    """A capacity limiter that admits every request.

    Attributes:
        events: Each reserve and release, in order.
    """

    def __init__(self) -> None:
        self.events: list[str] = []

    async def reserve(self, scope: CapacityScope) -> str:
        """Record the reservation and admit it."""
        del scope
        self.events.append("reserve")
        return "lease"

    async def release(self, scope: CapacityScope, lease_id: str) -> None:
        """Record the release."""
        del scope, lease_id
        self.events.append("release")

    async def aclose(self) -> None:
        """Release nothing."""


@pytest.mark.asyncio
async def test_a_search_holds_a_capacity_slot_and_stops_at_the_deadline(
    client: AsyncClient, world: CanarySearchWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled search ends with 504, and gives back the slot it held while it ran.

    Mutant killed: the route without the capacity dependency, so stalled searches pile up
    with no deadline and no limit per caller.
    """
    app = client._transport.app  # type: ignore[attr-defined]  # the app under test
    limiter = _RecordingLimiter()

    async def stalled(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(app.state, "api_capacity_limiter", limiter)
    monkeypatch.setattr(
        app.state,
        "settings",
        app.state.settings.model_copy(update={"api_request_timeout_seconds": 0.2}),
    )
    monkeypatch.setattr(SearchOps, "search", stalled)

    response = await _search(client, world, "hr.user", {"query": "CANARY-RECRUITING"})

    assert response.status_code == 504, response.text
    assert response.json()["error"]["code"] == "deadline_exceeded"
    assert limiter.events == ["reserve", "release"]


@pytest.mark.asyncio
async def test_search_eng_user_narrowed_to_employees_is_404(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """eng.user naming the EMPLOYEES source gets the one 404, before any embedding or Qdrant call.

    Mutants killed: the source narrowing ignored, which answers 200 with eng.user's own
    scope; the query embedded before ``check_request``.
    """
    response = await _search(
        client,
        world,
        "eng.user",
        {"query": "CANARY-EMPLOYEES", "source_ids": [str(canary_source_id("employees"))]},
    )

    assert response.status_code == 404
    assert envelope(response) == NOT_FOUND
    assert str(canary_source_id("employees")) not in response.text
    assert world.raw_calls == []
    assert world.embed_requests == []
    _assert_no_leak(response, "eng.user")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "value"),
    [("eq", CONNECTION_REF), ("in", [CONNECTION_REF])],
    ids=["eq", "in"],
)
async def test_bypass_search_connection_filter_is_refused(
    client: AsyncClient, world: CanarySearchWorld, op: str, value: object
) -> None:
    """A ``connection`` condition is refused on field ``filters``, without echoing the ref.

    Search narrows by ``project_ids`` and ``source_ids``. Dropping the condition would search
    the caller's whole scope instead of the narrowing it asked for.

    Mutant killed: the connection refusal deleted, so the narrowing is silently dropped.
    """
    response = await _search(
        client,
        world,
        "eng.user",
        {
            "query": "CANARY-TECH",
            "filters": {"and": [{"field": "connection", "op": op, "value": value}]},
        },
    )

    assert response.status_code == 422
    assert envelope(response) == {
        "code": "validation_error",
        "message": CONNECTION_FILTER_REFUSED,
        "details": [{"field": "filters", "issue": CONNECTION_FILTER_REFUSED}],
    }
    assert CONNECTION_REF not in response.text
    assert world.raw_calls == []
    assert world.embed_requests == []
    _assert_no_leak(response, "eng.user")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["project_ids", "source_ids"])
async def test_bypass_search_empty_narrowing_list_is_refused(
    client: AsyncClient, world: CanarySearchWorld, field: str
) -> None:
    """An empty ``project_ids`` or ``source_ids`` list is a 422, never the whole scope.

    A client that builds the list from its own selection and ends with none must not get
    every passage of the key's grants back.

    Mutant killed: ``min_length`` dropped from the narrowing lists, so an empty list
    searches the whole scope.
    """
    response = await _search(client, world, "eng.user", {"query": "CANARY-TECH", field: []})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert [detail["field"] for detail in error["details"]] == [field]
    assert world.raw_calls == []
    assert world.embed_requests == []
    _assert_no_leak(response, "eng.user")


@pytest.mark.asyncio
async def test_search_eng_user_filtered_to_employees_source_is_empty_200(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """A filter on the EMPLOYEES source scope only narrows eng.user's search, to nothing.

    The same filter on the TECH source scope finds the TECH documents, so the filter reaches
    the search rather than every filtered search coming back empty.

    Mutants killed: the request's filters dropped, which returns eng.user's whole scope; the
    request's filters combined with the access scope by OR, which reads the EMPLOYEES source.
    """
    employees = await _search(
        client,
        world,
        "eng.user",
        {
            "query": "CANARY-EMPLOYEES",
            "filters": {
                "and": [{"field": "source_scope_id", "op": "eq", "value": "canary-employees"}]
            },
        },
    )
    tech = await _search(
        client,
        world,
        "eng.user",
        {
            "query": "CANARY-TECH",
            "filters": {"and": [{"field": "source_scope_id", "op": "eq", "value": "canary-tech"}]},
        },
    )

    assert _items(employees) == []
    assert {item["document_id"] for item in _items(tech)} == _documents_of("tech")
    assert world.raw_calls != []
    _assert_no_leak(employees, "eng.user")
    _assert_no_leak(tech, "eng.user")


@pytest.mark.asyncio
async def test_search_nogroup_user_is_empty_without_a_vector_call(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """A key without groups gets no hit, and its search never reaches Qdrant or the embedder.

    Mutants killed: the empty-scope short-circuit moved after the query embedding, or
    removed, so the HTTP search reaches the embedder and Qdrant.
    """
    response = await _search(client, world, "nogroup.user", {"query": "CANARY-TECH"})

    assert _items(response) == []
    assert world.raw_calls == []
    assert world.embed_requests == []
    _assert_no_leak(response, "nogroup.user")


@pytest.mark.asyncio
async def test_search_final_check_drop_is_silent_and_counted(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """The superseded EMPLOYEES version is left out without a trace in the body, and counted once.

    Mutants killed: the final check without its version comparison, or keeping every hit,
    either of which returns the superseded version's stale text. Removing only one of the
    two final checks is caught by the engine tests, not here.
    """
    employees_canary = _canary_document("employees")

    response = await _search(client, world, "hr.user", {"query": STALE_EMPLOYEES_TOKEN})

    items = _items(response)
    versions = {item["document_version_id"] for item in items}
    assert str(canary_version_id(employees_canary, 1)) not in versions
    assert str(canary_version_id(employees_canary, 2)) in versions
    assert all(STALE_EMPLOYEES_TOKEN not in item["text"] for item in items)
    assert set(response.json()) == {"items"}
    assert world.drops == [{DropReason.NOT_ACTIVE: 1}]
    _assert_no_leak(response, "hr.user")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", sorted(IDENTITY_FIELDS))
async def test_bypass_identity_in_search_body_is_refused(
    client: AsyncClient, world: CanarySearchWorld, field: str
) -> None:
    """A body naming a user, group, principal or tenant is refused before any search (H10).

    The 422 names the body, never the field or the value the caller sent.

    Mutant killed: ``extra="ignore"`` on the search body, which searches as the key and
    hides that the field was dropped.
    """
    value = IDENTITY_FIELDS[field](world)

    response = await _search(client, world, "eng.user", {"query": "CANARY-EMPLOYEES", field: value})

    assert response.status_code == 422
    assert envelope(response) == {
        "code": "validation_error",
        "message": "Request validation failed",
        "details": [{"field": "body", "issue": "unknown field"}],
    }
    assert value not in response.text
    assert world.raw_calls == []
    assert world.embed_requests == []
    _assert_no_leak(response, "eng.user")


@pytest.mark.asyncio
async def test_bypass_search_facet_filter_is_403_graph_search_closed(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """A ``facet.*`` filter needs graph search, which is closed: 403 before any store call.

    The world has no graph store, so the refusal is shown by the absence of every read: no
    query embedding and no Qdrant search or facet call.

    Mutant killed: the facet clause dropped from the graph-lane check, which runs the search.
    """
    response = await _search(
        client,
        world,
        "eng.user",
        {
            "query": "CANARY-TECH",
            "filters": {"and": [{"field": "facet.skill", "op": "eq", "value": "python"}]},
        },
    )

    assert response.status_code == 403
    assert envelope(response) == {
        "code": "graph_search_closed",
        "message": "graph search is closed",
        "details": None,
    }
    assert world.raw_calls == []
    assert world.embed_requests == []
    _assert_no_leak(response, "eng.user")


@pytest.mark.asyncio
async def test_bypass_search_without_a_valid_key_is_401(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """No key and an unknown key get the same 401, and nothing is searched.

    Mutant killed: a 401 whose message tells a missing key from an unknown one.
    """
    missing = await client.post(SEARCH_PATH, json={"query": "CANARY-TECH"})
    unknown = await client.post(
        SEARCH_PATH,
        json={"query": "CANARY-TECH"},
        headers=bearer("not-a-harborrag-key"),
    )

    assert missing.status_code == unknown.status_code == 401
    assert envelope(missing) == envelope(unknown)
    assert world.raw_calls == []
    assert _found_canaries(missing) == _found_canaries(unknown) == set()


@pytest.mark.asyncio
async def test_search_errors_name_no_tenant_project_or_source(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """No 404 or 503 body of a search names a tenant, a project or a source.

    Mutant killed: a not-found message that names the project the caller's grants miss.
    """
    narrowings = [
        ("hr.user", {"project_ids": [PROJECT_INTERNAL]}),
        ("hr.user", {"project_ids": [PROJECT_B]}),
        ("hr.user", {"project_ids": [RANDOM_PROJECT]}),
        ("eng.user", {"source_ids": [str(canary_source_id("employees"))]}),
        ("eng.user", {"source_ids": [str(canary_source_id("tenantb"))]}),
    ]
    not_found = [
        await _search(client, world, key_name, {"query": "CANARY-EMPLOYEES", **narrowing})
        for key_name, narrowing in narrowings
    ]
    warm = await _search(client, world, "eng.user", {"query": "CANARY-TECH"})
    assert warm.status_code == 200
    world.store.fail = True
    unavailable = [
        await _search(client, world, "eng.user", {"query": "CANARY-TECH"}),
        await _search(
            client,
            world,
            "eng.user",
            {"query": "CANARY-TECH", "source_ids": [str(canary_source_id("tech"))]},
        ),
    ]

    assert [response.status_code for response in not_found] == [404] * len(narrowings)
    assert [response.status_code for response in unavailable] == [503, 503]
    for response in (*not_found, *unavailable):
        named = {name for name in NAMES_ERRORS_MUST_NOT_HOLD if name in response.text}
        assert named == set(), response.text
        assert _found_canaries(response) == set()


def test_search_openapi_documents_narrowing_and_every_error() -> None:
    """The API docs show the optional narrowing, its limits, every error and the cache header.

    Mutants killed: ``max_length`` dropped from ``project_ids``, an error left undocumented,
    the route published with another access class or action, and the 200's
    ``Cache-Control: no-store`` left undocumented.
    """
    document = create_fastapi_app(ApiSettings(docs_enabled=True)).openapi()
    operation = document["paths"][SEARCH_PATH]["post"]
    request_ref = operation["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    request_schema = document["components"]["schemas"][request_ref.rsplit("/", 1)[-1]]

    assert (operation["x-access"], operation["x-action"]) == ("protected", "search")
    assert operation["tags"] == ["Search"]
    assert {"project_ids", "source_ids"}.isdisjoint(request_schema.get("required", []))
    for name in ("project_ids", "source_ids"):
        [array] = [
            option
            for option in request_schema["properties"][name]["anyOf"]
            if option.get("type") == "array"
        ]
        assert (array["minItems"], array["maxItems"]) == (1, 20), name
    responses = operation["responses"]
    assert responses["200"]["headers"]["Cache-Control"]["schema"] == {
        "type": "string",
        "const": "no-store",
    }
    for status in ("400", "401", "403", "404", "422", "429", "503", "504"):
        assert responses[status]["content"]["application/json"]["schema"] == ERROR_REF, status
    assert "tenant_required" in responses["400"]["description"]
    assert "forbidden" in responses["403"]["description"]
    assert "graph_search_closed" in responses["403"]["description"]
    assert "not_found" in responses["404"]["description"]


def test_search_is_a_reader_action() -> None:
    """Search is a PROTECTED ``SEARCH`` entry served through the port, over HTTP only.

    A role too low cannot happen for a reader action, so this pins the entry instead.

    Mutant killed: the search entry typed with an admin action, which refuses readers.
    """
    spec = OPERATIONS["search"]

    assert spec.access == RouteAccess(RouteClass.PROTECTED, Action.SEARCH)
    assert spec.role == "reader"
    assert spec.port is True
    assert HTTP_ONLY["search"] == "Searches as the presented key; the CLI chats instead"


async def _chat(
    client: AsyncClient,
    world: CanarySearchWorld,
    key_name: str,
    body: dict[str, Any],
    **headers: str,
) -> Response:
    """Send ``body`` to ``POST /v1/chat/completions`` with the corpus key ``key_name``."""
    return await client.post(
        CHAT_PATH, json=body, headers={**bearer(world.keys[key_name]), **headers}
    )


def _prompt_evidence(service: MockAppService) -> str:
    """Return the last prompt the chat model got, without the question it ends with."""
    return str(service.chat.requests[-1].messages[-1].content).rsplit("\n\nQuestion: ", 1)[0]


def _citations(response: Response) -> list[dict[str, Any]]:
    """Return the citations of a successful completion."""
    assert response.status_code == 200, response.text
    citations: list[dict[str, Any]] = response.json()["citations"]
    return citations


@pytest.mark.asyncio
async def test_chat_eng_user_cites_only_technical_docs(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> None:
    """eng.user's answer cites, and its prompt holds, only TECH and ARCH passages.

    Mutant killed: chat retrieving with a whole-tenant scope, which puts the EMPLOYEES, RECRUITING and
    NOGRANT canaries in the prompt and the citations.
    """
    service.chat.answer = CITE_THREE

    response = await _chat(client, world, "eng.user", {"message": CHAT_QUESTION, "mode": "instant"})

    citations = _citations(response)
    assert len(citations) == 3
    assert {citation["document_id"] for citation in citations} <= _documents_of("tech", "arch")
    evidence = _prompt_evidence(service)
    assert {token for token in _expected("eng.user").never_find if token in evidence} == set()
    assert {token for token in _expected("eng.user").must_find if token not in evidence} == set()
    assert STALE_EMPLOYEES_TOKEN not in evidence
    _assert_no_leak(response, "eng.user")


@pytest.mark.asyncio
async def test_chat_nogroup_user_answers_with_no_evidence(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> None:
    """A key without groups gets an answer with no citations, and chat never reaches Qdrant.

    The same question from ``eng.user`` right after is cited, so the empty answer is the
    scope's doing and not a chat that cites nothing.

    Mutant killed: the empty-scope short-circuit bypassed in chat.
    """
    service.chat.answer = CITE_THREE
    body = {"message": CHAT_QUESTION, "mode": "instant"}

    nogroup = await _chat(client, world, "nogroup.user", body)

    assert _citations(nogroup) == []
    assert world.raw_calls == []
    assert world.embed_requests == []
    assert _found_canaries(nogroup) == set()
    assert _citations(await _chat(client, world, "eng.user", body)) != []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "project_id",
    [PROJECT_INTERNAL, RANDOM_PROJECT, PROJECT_B],
    ids=["internal_eng", "random_project", "tenantb_project"],
)
async def test_chat_session_project_outside_grants_is_404(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService, project_id: str
) -> None:
    """hr.user starting a session on a project it may not read gets the one 404 and no session.

    Mutant killed: the session created, or the project looked up, before narrowing (an
    unknown project then answers the project store's own message).
    """
    refused = await client.post(
        SESSIONS_PATH,
        json={"project_id": project_id},
        headers=bearer(world.keys["hr.user"]),
    )

    assert refused.status_code == 404
    assert envelope(refused) == NOT_FOUND
    assert project_id not in refused.text
    assert service.conversation_sessions == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key_name", "narrowing"),
    [
        ("hr.user", {"project_ids": [PROJECT_INTERNAL]}),
        ("hr.user", {"project_ids": [RANDOM_PROJECT]}),
        ("eng.user", {"connections": [f"{PROJECT_A}/employees"]}),
    ],
    ids=["project", "random_project", "connection"],
)
async def test_bypass_chat_narrowing_outside_grants_is_404(
    client: AsyncClient,
    world: CanarySearchWorld,
    service: MockAppService,
    key_name: str,
    narrowing: dict[str, list[str]],
) -> None:
    """A project or connection outside the grants answers the one 404 before any search.

    Mutants killed: ``require_project`` consulted before narrowing, which answers 422 for
    an unknown project (``random_project``); the catalog consulted before narrowing, which
    answers 200 or 409 (``project``); the connections' sources never narrowed into the
    scope, which answers 200 (``connection``).
    """
    response = await _chat(
        client, world, key_name, {"message": CHAT_QUESTION, "mode": "instant", **narrowing}
    )

    assert response.status_code == 404
    assert envelope(response) == NOT_FOUND
    named = {name for name in NAMES_ERRORS_MUST_NOT_HOLD if name in response.text}
    assert named == set()
    assert world.raw_calls == []
    assert world.embed_requests == []
    assert service.chat.requests == []
    assert _found_canaries(response) == set()


@pytest.mark.asyncio
async def test_bypass_chat_graph_search_is_403_graph_search_closed(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> None:
    """A ``facet.*`` filter in a chat turn answers 403, stores nothing and spends no key (C6).

    The same key and body sent again get the same 403, so the idempotency claim was given
    back rather than recorded.

    Mutant killed: the ``facet.*`` check removed from ``retrieve``'s graph refusal.
    """
    created = await client.post(SESSIONS_PATH, json={}, headers=bearer(world.keys["eng.user"]))
    assert created.status_code == 201, created.text
    body = {
        "session_id": created.json()["session_id"],
        "message": CHAT_QUESTION,
        "mode": "instant",
        "filters": {"and": [{"field": "facet.skill", "op": "eq", "value": "python"}]},
    }

    first = await _chat(client, world, "eng.user", body, **{"Idempotency-Key": "graph-1"})
    again = await _chat(client, world, "eng.user", body, **{"Idempotency-Key": "graph-1"})

    for response in (first, again):
        assert response.status_code == 403
        assert envelope(response) == {
            "code": "graph_search_closed",
            "message": "graph search is closed",
            "details": None,
        }
    page = await service.conversations.list_conversations(
        tenant_id=TENANT_A, user_id=str(world.store.user_id("eng.user"))
    )
    assert [row.message_count for row in page.conversations] == [0]
    assert world.raw_calls == []
    assert world.embed_requests == []
    assert service.chat.requests == []


@pytest.mark.asyncio
async def test_chat_sessions_list_and_create_are_open_under_acl(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """hr.user starts a session on a project it partly reads, and finds it in its listing."""
    headers = bearer(world.keys["hr.user"])

    created = await client.post(SESSIONS_PATH, json={"project_id": PROJECT_A}, headers=headers)
    listed = await client.get(SESSIONS_PATH, headers=headers)

    assert created.status_code == 201, created.text
    assert created.json()["project_id"] == PROJECT_A
    assert listed.status_code == 200, listed.text
    assert [item["session_id"] for item in listed.json()["items"]] == [created.json()["session_id"]]
