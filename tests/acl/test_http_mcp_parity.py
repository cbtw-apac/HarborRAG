"""HTTP and MCP give one key the same documents, over one canary world.

Each test serves the world over ``POST /v1/search`` and over the MCP ``vector_search``
tool, sends both the same key and the same arguments, and compares the answers as sets,
never in rank order. No test changes the world or advances its clock, so the module shares
one world per parameter. Every answer is read whole: the HTTP body, and every content block,
the error flag and the structured result of the MCP call. Every security test names the
mutant it kills. Every key is synthetic, and a test never prints one.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass

import pytest
from acl_support import ManualClock, mcp_client, served_world
from app_test_access import NOT_FOUND, bearer, canary_client, envelope
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from httpx import AsyncClient, Response
from mcp.types import TextContent

from harborrag_core.ports.access import PermissionReader
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import LocatedResources, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_B,
    ExpectedAccess,
    canary_document_id,
    canary_source_id,
)
from harborrag_runtime.testing.acl_world import CanarySearchWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio(loop_scope="module")]

SEARCH_PATH = "/v1/search"
SEARCH_TOOL = "vector_search"
ENG_USER = "eng.user"
CANARY_TOKENS = tuple(sorted(source.canary for source in CANARY_CORPUS.sources))
"""The canary token of every corpus source, each searched once per world."""
SEARCH_CONTROLS: Mapping[str, object] = {"top_k": 20, "lane": "hybrid"}
"""What both surfaces get besides the query.

``top_k`` is above eng.user's six in-scope documents, three in each of its two sources, and
within both surfaces' caps, so each returns the whole in-scope set whatever the tie order.
"""
MCP_ONLY_CONTROLS: Mapping[str, object] = {"score_threshold": 0.0}
"""The threshold ``vector_search`` defaults, set to the no threshold HTTP applies."""
NOT_FOUND_TEXT = "not_found: not found"
"""The whole text of an MCP call refused as outside the grants."""
ALL_DOCUMENT_IDS = frozenset(
    str(canary_document_id(document)) for document in CANARY_CORPUS.documents
)
CANARY_TOKEN = re.compile(r"CANARY(?:-[A-Z]+)+")
"""A canary token, such as ``CANARY-EMPLOYEES`` or ``CANARY-EMPLOYEES-SUPERSEDED``, matched whole."""
GRANTED_NARROWINGS: tuple[tuple[Mapping[str, object], tuple[str, ...]], ...] = (
    ({"source_ids": [str(canary_source_id("tech"))]}, ("tech",)),
    ({"project_ids": [PROJECT_A]}, ("tech",)),
)
"""eng.user's names that reach something, with the sources whose documents each one leaves.

eng.user's grants cover the technical source of project A but not the project, so naming
project A narrows to that one source.
"""
REFUSED_NARROWINGS: tuple[Mapping[str, object], ...] = (
    {"source_ids": [str(canary_source_id("employees"))]},
    {"source_ids": ["src_random"]},
    {"project_ids": [PROJECT_B]},
)
"""Names outside eng.user's grants: an ungranted source, a missing one, another tenant's project."""


@dataclass(frozen=True)
class _Answer:
    """Everything an MCP client receives from one tool call.

    Attributes:
        texts: The text of each content block, in order.
        is_error: Whether the server marked the call as failed.
        structured: The structured result, or ``None`` when the call failed.
    """

    texts: tuple[str, ...]
    is_error: bool
    structured: dict[str, object] | None


@dataclass(frozen=True)
class _Surfaces:
    """One key's HTTP client and MCP session on the same world.

    Attributes:
        http: A client of the app served over the world.
        mcp: An MCP session on the reader catalog served over the world.
        headers: The key's ``Authorization`` header, for the HTTP requests.
    """

    http: AsyncClient
    mcp: Client[StreamableHttpTransport]
    headers: Mapping[str, str]


@dataclass(frozen=True)
class _Searched:
    """One search sent to both surfaces, and what each answered.

    Attributes:
        narrowing: The projects and sources the search named.
        response: The HTTP response.
        answer: Everything the MCP client received.
        lookups: The ``locate`` calls both searches made in the world's permission store.
    """

    narrowing: Mapping[str, object]
    response: Response
    answer: _Answer
    lookups: int


@pytest.fixture
def world(shared_world: CanarySearchWorld) -> CanarySearchWorld:
    """Return the module's shared world."""
    return shared_world


@pytest.fixture
def clock(shared_clock: ManualClock) -> ManualClock:
    """Return the clock of the shared world's key cache, which no test here advances."""
    return shared_clock


@pytest.fixture
def world_reader(shared_world_reader: PermissionReader) -> PermissionReader:
    """Return the permission store the shared world reads."""
    return shared_world_reader


def _expected(name: str) -> ExpectedAccess:
    """Return what the canary key ``name`` must and must not find."""
    return next(expected for expected in CANARY_CORPUS.expected if name == expected.key_name)


def _documents_of(*source_keys: str) -> set[str]:
    """Return the document ID of every corpus document in the given sources."""
    return {
        str(canary_document_id(document))
        for document in CANARY_CORPUS.documents
        if document.source_key in source_keys
    }


def _mentioned_documents(serialized: str) -> set[str]:
    """Return every corpus document whose ID appears anywhere in ``serialized``."""
    return {document_id for document_id in ALL_DOCUMENT_IDS if document_id in serialized}


def _tokens(serialized: str) -> set[str]:
    """Return every canary token in ``serialized``, with each token's shorter prefixes.

    ``CANARY-EMPLOYEES-SUPERSEDED`` also counts as ``CANARY-EMPLOYEES``, so a ``never_find`` naming the
    EMPLOYEES canary catches a superseded EMPLOYEES passage.
    """
    tokens: set[str] = set()
    for token in CANARY_TOKEN.findall(serialized):
        parts = token.split("-")
        tokens.update("-".join(parts[:end]) for end in range(2, len(parts) + 1))
    return tokens


def _http_documents(response: Response) -> set[str]:
    """Return the documents of a successful search, checking the whole body names no other."""
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    documents = {str(item["document_id"]) for item in items}
    assert _mentioned_documents(response.text) == documents
    return documents


def _mcp_documents(answer: _Answer) -> set[str]:
    """Return the documents of a successful search, checking the whole answer names no other."""
    assert not answer.is_error, answer.texts
    assert answer.structured is not None
    assert answer.structured["ok"] is True
    passages = answer.structured["results"]
    assert isinstance(passages, list)
    documents = {str(passage["metadata"]["document_id"]) for passage in passages}
    assert _mentioned_documents(json.dumps(asdict(answer))) == documents
    return documents


async def _call(
    session: Client[StreamableHttpTransport], arguments: Mapping[str, object]
) -> _Answer:
    """Call ``vector_search`` and return everything the client received, a failure included."""
    result = await session.call_tool(SEARCH_TOOL, dict(arguments), raise_on_error=False)
    texts = tuple(block.text for block in result.content if isinstance(block, TextContent))
    assert len(texts) == len(result.content)
    structured = result.structured_content
    assert structured is None or isinstance(structured, dict)
    return _Answer(texts, result.is_error, structured)


@asynccontextmanager
async def _surfaces(
    world: CanarySearchWorld, clock: ManualClock, key_name: str
) -> AsyncIterator[_Surfaces]:
    """Serve the world over HTTP and MCP, and open both as ``key_name``.

    The MCP client lists the tools first, as a client does on connecting.

    Args:
        world: The canary search world to serve.
        clock: The clock the world's key cache reads.
        key_name: The canary key that calls both surfaces.

    Yields:
        _Surfaces: The HTTP client, the MCP session and the key's header.
    """
    authorization = f"Bearer {world.keys[key_name]}"
    app, _ = served_world(world, clock)
    async with canary_client(world) as http, app.router.lifespan_context(app):
        async with mcp_client(app, authorization) as mcp:
            await mcp.list_tools()
            yield _Surfaces(http, mcp, bearer(world.keys[key_name]))


async def _search_both(
    surfaces: _Surfaces, arguments: Mapping[str, object]
) -> tuple[Response, _Answer]:
    """Send the same search to ``POST /v1/search`` and to ``vector_search``."""
    body = {**arguments, **SEARCH_CONTROLS}
    response = await surfaces.http.post(SEARCH_PATH, json=body, headers=dict(surfaces.headers))
    answer = await _call(surfaces.mcp, {**body, **MCP_ONLY_CONTROLS})
    return response, answer


def _located(monkeypatch: pytest.MonkeyPatch, reader: PermissionReader) -> list[Narrowing]:
    """Record the names of every ``locate`` call ``reader`` answers from now on."""
    calls: list[Narrowing] = []
    locate = reader.locate

    async def recorded(tenant_id: TenantId, narrowing: Narrowing) -> LocatedResources:
        calls.append(narrowing)
        return await locate(tenant_id, narrowing)

    monkeypatch.setattr(reader, "locate", recorded)
    return calls


async def _narrowed_searches(
    world: CanarySearchWorld,
    clock: ManualClock,
    reader: PermissionReader,
    monkeypatch: pytest.MonkeyPatch,
    narrowings: Sequence[Mapping[str, object]],
) -> list[_Searched]:
    """Send eng.user's search for ``CANARY`` to both surfaces, once per narrowing.

    Args:
        world: The canary search world to serve.
        clock: The clock the world's key cache reads.
        reader: The permission store the world reads, whose ``locate`` calls are counted.
        monkeypatch: Undoes the counting when the test ends.
        narrowings: The projects and sources each search names.

    Returns:
        Each search, in order, with both answers and its lookups.
    """
    located = _located(monkeypatch, reader)
    searched: list[_Searched] = []
    async with _surfaces(world, clock, ENG_USER) as surfaces:
        for narrowing in narrowings:
            before = len(located)
            response, answer = await _search_both(surfaces, {"query": "CANARY", **narrowing})
            searched.append(_Searched(narrowing, response, answer, len(located) - before))
    return searched


@pytest.mark.parametrize("token", CANARY_TOKENS)
async def test_eng_user_mcp_and_http_return_the_same_documents(
    world: CanarySearchWorld, clock: ManualClock, token: str
) -> None:
    """eng.user searching a canary token gets the same documents over HTTP and over MCP.

    Both answers hold exactly the technical and internal documents, the whole in-scope set,
    and neither names a canary eng.user must never find.

    Kills: MCP building a whole-tenant context, so MCP finds EMPLOYEES and HTTP does not.
    """
    expected = _expected(ENG_USER)

    async with _surfaces(world, clock, ENG_USER) as surfaces:
        response, answer = await _search_both(surfaces, {"query": token})

    http_documents = _http_documents(response)
    assert _mcp_documents(answer) == http_documents
    assert http_documents == _documents_of("tech", "arch")
    assert _tokens(response.text) & expected.never_find == set()
    assert _tokens(json.dumps(asdict(answer))) & expected.never_find == set()


async def test_named_sources_and_projects_narrow_both_surfaces_alike(
    world: CanarySearchWorld,
    clock: ManualClock,
    world_reader: PermissionReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """eng.user naming its own source, or a partly granted project, gets equal documents.

    Each surface resolves the names with one lookup in the permission store the world reads,
    which is PostgreSQL in the ``server`` world.

    Kills: MCP ignoring the names, which returns the internal documents too; a partly
    granted project widened to the whole project, which returns EMPLOYEES and RECRUITING documents; and
    narrowing resolved without the PostgreSQL ``locate``, which counts fewer than two
    lookups.
    """
    narrowings = [narrowing for narrowing, _ in GRANTED_NARROWINGS]

    searched = await _narrowed_searches(world, clock, world_reader, monkeypatch, narrowings)

    for search, (_, source_keys) in zip(searched, GRANTED_NARROWINGS, strict=True):
        http_documents = _http_documents(search.response)
        assert _mcp_documents(search.answer) == http_documents, search.narrowing
        assert http_documents == _documents_of(*source_keys), search.narrowing
        assert search.lookups == 2, search.narrowing


async def test_naming_an_item_outside_the_grants_is_not_found_on_both_surfaces(
    world: CanarySearchWorld,
    clock: ManualClock,
    world_reader: PermissionReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """eng.user naming EMPLOYEES, a missing source or another tenant's project is not found alike.

    HTTP answers the 404 envelope and MCP the not-found text, after one lookup each in the
    permission store the world reads, and before any embedding or vector read.

    Kills: MCP ignoring the names, which searches eng.user's whole scope and answers ok; an
    existing but ungranted source answered unlike a missing one; and narrowing resolved
    without the PostgreSQL ``locate``, which counts fewer than two lookups.
    """
    searched = await _narrowed_searches(world, clock, world_reader, monkeypatch, REFUSED_NARROWINGS)

    for search in searched:
        assert search.response.status_code == 404, search.narrowing
        assert envelope(search.response) == NOT_FOUND, search.narrowing
        assert search.answer == _Answer((NOT_FOUND_TEXT,), is_error=True, structured=None)
        assert search.lookups == 2, search.narrowing
    assert world.raw_calls == []
    assert world.embed_requests == []
