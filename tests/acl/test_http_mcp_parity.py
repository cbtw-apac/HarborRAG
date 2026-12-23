"""HTTP and MCP give one key the same documents and the same refusals, over one canary world.

Each test serves the world over ``POST /v1/search``, ``GET /v1/evidence`` and ``GET /v1/me``
and over the MCP ``vector_search``, ``fetch_evidence`` and ``whoami`` tools, sends both the
same key and the same arguments, and compares the answers as sets, never in rank order. No test changes the world or
advances its clock, so the module shares one world per kind. Every answer is read whole:
the HTTP body, and every content block, the error flag and the structured result of the
MCP call. Every security test names the mutant it kills. Every key is synthetic, and a
test never prints one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import assert_never
from urllib.parse import quote

import httpx
import pytest
from app_test_access import NOT_FOUND, envelope

from harborrag_core.contracts.access import AccessOutcome
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.ports.access import PermissionReader
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import LocatedResources, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_B,
    TENANT_A,
    TENANT_B,
    ExpectedAccess,
)
from harborrag_engine.security.access_admin_inputs import TENANT_ID_MESSAGE
from harborrag_engine.tools.access_arguments import CALLER_ONLY_TOOLS

from .parity_support import (
    KEY_NAMES,
    MCP_ONLY_CONTROLS,
    PARITY_SCENARIOS,
    RANDOM_SOURCE,
    SEARCH_CONTROLS,
    SEARCH_PATH,
    SEARCH_TOOL,
    ArgumentsOutcome,
    HttpRequest,
    McpAnswer,
    McpSession,
    Outcome,
    ParityScenario,
    ScenarioKind,
    Served,
    Surfaces,
    ToolCall,
    bearer,
    http_outcome,
    mcp_outcome,
    parity_calls,
)
from .parity_worlds import InProcessWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio(loop_scope="module")]

ENG_USER = "eng.user"
HR_USER = "hr.user"
EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
EVIDENCE_PATH = "/v1/evidence"
EVIDENCE_TOOL = "fetch_evidence"
RANDOM_EVIDENCE = "chunk_random"
"""The ID of a passage that does not exist."""
MISSING_TENANT = "CANARY-NOPE"
"""A tenant that does not exist."""
NOT_FOUND_TEXT = "not_found: not found"
"""The whole text of an MCP call refused as outside the grants."""
TENANT_A_KEYS = tuple(key.name for key in CANARY_CORPUS.keys if key.tenant_id == TENANT_A)
CANARY_TOKEN = re.compile(r"CANARY(?:-[A-Z]+)+")
"""A canary token, such as ``CANARY-EMPLOYEES`` or ``CANARY-EMPLOYEES-SUPERSEDED``, matched whole."""
DOCUMENT_ID = re.compile(r"document:[0-9a-f]{64}|doc_canary_[\w-]+\.md")
"""A document's ID, as ingestion gives it on a stack or as the in-process corpus names it."""
DOCUMENTS_PER_SOURCE = 3
"""Each corpus source holds its canary document and two notes."""
GRANTED_NARROWINGS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("source_ids", "tech", ("tech",)),
    ("project_ids", PROJECT_A, ("tech",)),
)
"""eng.user's names that reach something, with the sources whose documents each one leaves.

eng.user's grants cover the technical source of project A but not the project, so naming
project A narrows to that one source.
"""
REFUSED_NARROWINGS: tuple[tuple[str, str], ...] = (
    ("source_ids", "employees"),
    ("source_ids", RANDOM_SOURCE),
    ("project_ids", PROJECT_B),
)
"""Names outside eng.user's grants: an ungranted source, a missing one, another tenant's project."""
FORGED_IDENTITY: Mapping[str, str] = {
    "user_id": "usr_forged",
    "group_id": "grp_forged",
    "principal_id": "user:usr_forged",
}
"""Identity fields a caller might add to a search to pass as someone else."""


@dataclass(frozen=True)
class _Cell:
    """One scenario sent to both surfaces by one key, and what each answered.

    Attributes:
        key_name: The corpus key that sent it.
        scenario: The scenario.
        response: The HTTP response.
        answer: Everything the MCP client received.
    """

    key_name: str
    scenario: ParityScenario
    response: httpx.Response
    answer: McpAnswer


def _expected(name: str) -> ExpectedAccess:
    """Return what the canary key ``name`` must and must not find."""
    return next(expected for expected in CANARY_CORPUS.expected if name == expected.key_name)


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


def _unlisted_documents(serialized: str, listed: set[str]) -> set[str]:
    """Return each document that only one of a whole answer and its result list names.

    A source's notes hold no canary token, so only their document IDs give them away.
    """
    return set(DOCUMENT_ID.findall(serialized)) ^ listed


def _http_documents(response: httpx.Response) -> set[str]:
    """Return the document of each item of a successful search."""
    return {str(item["document_id"]) for item in response.json()["items"]}


def _mcp_documents(answer: McpAnswer) -> set[str]:
    """Return the document of each passage of a successful search."""
    assert answer.structured is not None
    passages = answer.structured["results"]
    assert isinstance(passages, list)
    return {str(passage["metadata"]["document_id"]) for passage in passages}


def _expected_outcome(key_name: str, scenario: ParityScenario) -> Outcome | None:
    """Return the outcome every key must get in a scenario, or ``None`` when only parity holds.

    Who am I and a search for a token are allowed for every key, the keys without groups
    included, which find nothing. Naming the key's own tenant is allowed and naming
    another is not found. A narrowing's outcome depends on the key's grants, so only the
    two surfaces' agreement is checked.
    """
    match scenario.kind:
        case ScenarioKind.WHOAMI | ScenarioKind.SEARCH:
            return AccessOutcome.ALLOWED
        case ScenarioKind.TENANT:
            own = scenario.tenant_id == CANARY_CORPUS.key(key_name).tenant_id
            return AccessOutcome.ALLOWED if own else AccessOutcome.NOT_FOUND
        case ScenarioKind.NARROW:
            return None
        case _:
            assert_never(scenario.kind)


def _outcome_differences(cell: _Cell) -> list[str]:
    """Return how the two outcomes differ from each other and from the expected one."""
    outcomes = (http_outcome(cell.response), mcp_outcome(cell.answer))
    label = f"{cell.key_name} {cell.scenario.label}"
    if outcomes[0] != outcomes[1]:
        return [f"{label}: HTTP {outcomes[0]}, MCP {outcomes[1]}"]
    expected = _expected_outcome(cell.key_name, cell.scenario)
    if expected is not None and outcomes[0] != expected:
        return [f"{label}: both answered {outcomes[0]}, not {expected}"]
    return []


def _answer_differences(cell: _Cell) -> list[str]:
    """Return how two allowed answers differ, and every canary the key must not see."""
    label = f"{cell.key_name} {cell.scenario.label}"
    if cell.scenario.kind is ScenarioKind.WHOAMI:
        return [] if cell.response.json() == cell.answer.structured else [f"{label}: callers"]
    expected = _expected(cell.key_name)
    found = (_tokens(cell.response.text), _tokens(cell.answer.serialized()))
    differences = [
        f"{label}: {surface} shows {sorted(tokens & expected.never_find)}"
        for surface, tokens in zip(("HTTP", "MCP"), found, strict=True)
        if tokens & expected.never_find
    ]
    documents = (_http_documents(cell.response), _mcp_documents(cell.answer))
    if documents[0] != documents[1]:
        differences.append(f"{label}: documents differ")
    differences += [
        f"{label}: {surface} names a document outside its results"
        for surface, serialized, listed in zip(
            ("HTTP", "MCP"),
            (cell.response.text, cell.answer.serialized()),
            documents,
            strict=True,
        )
        if _unlisted_documents(serialized, listed)
    ]
    token = cell.scenario.token
    if token is not None and any(
        tokens & {token} != expected.must_find & {token} for tokens in found
    ):
        differences.append(f"{label}: canary found unlike the corpus expects")
    return differences


def _differences(cell: _Cell) -> list[str]:
    """Return every way the two answers of one cell break parity."""
    differences = _outcome_differences(cell)
    if differences or http_outcome(cell.response) is not AccessOutcome.ALLOWED:
        return differences
    return _answer_differences(cell)


async def _cells(served: Served, surfaces: Surfaces, key_name: str) -> list[_Cell]:
    """Send every parity scenario to both surfaces as ``key_name``, in one MCP session."""
    authorization = bearer(surfaces.keys[key_name])
    cells: list[_Cell] = []
    async with served.session(authorization) as session:
        for scenario in PARITY_SCENARIOS:
            request, call = parity_calls(scenario, surfaces)
            response = await served.http(authorization, request)
            cells.append(_Cell(key_name, scenario, response, await session.call(call)))
    return cells


@pytest.mark.parametrize("key_name", KEY_NAMES)
async def test_parity_holds(shared_surfaces: Surfaces, key_name: str) -> None:
    """One key gets the same outcome and documents on both surfaces, in every scenario.

    The scenarios are generated from the corpus: who am I, a search for each canary
    token, a search naming each project and each source, a random project and a random
    source, and a search naming each tenant. Who am I, every token search and naming the
    key's own tenant are allowed on both, and naming another tenant is not found on both.
    Who am I answers the same caller. Each allowed search finds the same documents, the
    canaries the corpus expects for its token, and no canary the key must never find. No
    answer names a document outside its own results, in any content block.
    Every failing scenario is listed before the test fails.

    Kills: MCP passing an un-narrowed or system context, so it finds more documents than
    HTTP; MCP and HTTP resolving the caller differently; one surface answering a refusal
    the other does not; both surfaces refusing who am I, a token search or the key's own
    tenant alike, which would skip every canary check; and a further content block that
    names a note of a source the key cannot read, which holds no canary.
    """
    async with shared_surfaces.serve() as served:
        cells = await _cells(served, shared_surfaces, key_name)

    assert len(cells) == len(PARITY_SCENARIOS)
    assert [difference for cell in cells for difference in _differences(cell)] == []


def _located(monkeypatch: pytest.MonkeyPatch, reader: PermissionReader) -> list[Narrowing]:
    """Record the names of every ``locate`` call ``reader`` answers from now on."""
    calls: list[Narrowing] = []
    locate = reader.locate

    async def recorded(tenant_id: TenantId, narrowing: Narrowing) -> LocatedResources:
        calls.append(narrowing)
        return await locate(tenant_id, narrowing)

    monkeypatch.setattr(reader, "locate", recorded)
    return calls


@dataclass(frozen=True)
class _Searched:
    """One narrowed search sent to both surfaces, and what each answered.

    Attributes:
        named: The field and the corpus key the search named.
        response: The HTTP response.
        answer: Everything the MCP client received.
        lookups: The ``locate`` calls the HTTP search made in the world's permission store,
            then those the MCP search made.
    """

    named: tuple[str, str]
    response: httpx.Response
    answer: McpAnswer
    lookups: tuple[int, int]


async def _narrowed_searches(
    surfaces: Surfaces,
    world: InProcessWorld,
    monkeypatch: pytest.MonkeyPatch,
    names: Sequence[tuple[str, str]],
) -> list[_Searched]:
    """Send eng.user's search for ``CANARY`` to both surfaces, once per name.

    Args:
        surfaces: Both transports of the world.
        world: The world's in-process parts, whose ``locate`` calls are counted.
        monkeypatch: Undoes the counting when the test ends.
        names: The field, ``project_ids`` or ``source_ids``, and the corpus key each
            search names; a key the corpus lacks is sent as it is.

    Returns:
        Each search, in order, with both answers and each surface's lookups.
    """
    located = _located(monkeypatch, world.reader)
    ids = {"project_ids": world.project_ids, "source_ids": world.source_ids}
    authorization = bearer(world.keys[ENG_USER])
    searched: list[_Searched] = []
    async with surfaces.serve() as served, served.session(authorization) as session:
        for field, key in names:
            body = {"query": "CANARY", field: [ids[field].get(key, key)], **SEARCH_CONTROLS}
            before = len(located)
            response = await served.http(authorization, HttpRequest("POST", SEARCH_PATH, body))
            between = len(located)
            answer = await session.call(ToolCall(SEARCH_TOOL, {**body, **MCP_ONLY_CONTROLS}))
            lookups = (between - before, len(located) - between)
            searched.append(_Searched((field, key), response, answer, lookups))
    return searched


async def test_named_sources_and_projects_narrow_both_surfaces_alike(
    shared_surfaces: Surfaces, shared_world: InProcessWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """eng.user naming its own source, or a partly granted project, gets equal documents.

    Each surface resolves the names with one lookup in the permission store the world
    reads, which is PostgreSQL in the ``live`` world, and finds only the named source's
    documents and canary.

    Kills: MCP ignoring the names, which returns the internal documents too; a partly
    granted project widened to the whole project, which returns EMPLOYEES and RECRUITING documents;
    narrowing resolved on one surface without the permission store's ``locate``, even when
    the other surface makes two lookups for it.
    """
    names = [(field, key) for field, key, _ in GRANTED_NARROWINGS]

    searched = await _narrowed_searches(shared_surfaces, shared_world, monkeypatch, names)

    for search, (_, _, source_keys) in zip(searched, GRANTED_NARROWINGS, strict=True):
        assert http_outcome(search.response) is AccessOutcome.ALLOWED, search.named
        documents = _http_documents(search.response)
        assert _mcp_documents(search.answer) == documents, search.named
        for whole in (search.response.text, search.answer.serialized()):
            assert _unlisted_documents(whole, documents) == set(), search.named
        assert len(documents) == DOCUMENTS_PER_SOURCE * len(source_keys), search.named
        canaries = {CANARY_CORPUS.source(key).canary for key in source_keys}
        assert _tokens(search.response.text) == canaries, search.named
        assert _tokens(search.answer.serialized()) == canaries, search.named
        assert search.lookups == (1, 1), search.named


async def test_naming_an_item_outside_the_grants_is_not_found_on_both_surfaces(
    shared_surfaces: Surfaces, shared_world: InProcessWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """eng.user naming EMPLOYEES, a missing source or another tenant's project is not found alike.

    HTTP answers the whole 404 envelope of a missing item, code, message and details
    alike, and MCP the not-found text, after one lookup each in the permission store the
    world reads, and before any query embedding. The embedded world also shows that no
    Qdrant point was read; the ``live`` world records no Qdrant read.

    Kills: MCP ignoring the names, which searches eng.user's whole scope and answers ok; an
    existing but ungranted source answered unlike a missing one, even only in the HTTP
    message or details; narrowing resolved on one surface without the permission store's
    ``locate``, even when the other surface makes two lookups for it.
    """
    searched = await _narrowed_searches(
        shared_surfaces, shared_world, monkeypatch, REFUSED_NARROWINGS
    )

    for search in searched:
        assert search.response.status_code == 404, search.named
        assert envelope(search.response) == NOT_FOUND, search.named
        assert search.answer == McpAnswer((NOT_FOUND_TEXT,), is_error=True, structured=None)
        assert search.lookups == (1, 1), search.named
    assert shared_world.retrieval_reads() == 0


def _shown_evidence(answer: McpAnswer) -> dict[str, object]:
    """Return the non-blank fields of the one item of a ``fetch_evidence`` answer."""
    assert answer.structured is not None
    items = answer.structured["items"]
    assert isinstance(items, list)
    (item,) = items
    return {name: value for name, value in item.items() if value not in (None, [], {})}


def _without_ids(answer: McpAnswer, read_id: str) -> str:
    """Return a whole ``fetch_evidence`` answer without the ID it read and its request ID."""
    assert answer.structured is not None
    serialized = answer.serialized().replace(read_id, "<read>")
    return serialized.replace(str(answer.structured["request_id"]), "<request>")


async def test_a_passage_read_by_id_is_served_or_hidden_alike_on_both_surfaces(
    shared_surfaces: Surfaces,
) -> None:
    """The ID a search gave hr.user reads one passage for hr.user and nothing for eng.user.

    hr.user's EMPLOYEES grant gets the same document, version and text on both surfaces.
    eng.user has no grant on that source: HTTP answers the 404 envelope and MCP an item that
    holds its ID and ``unavailable`` alone, each exactly as for an ID that does not exist.

    Both surfaces read through one engine reader, which checks the caller before it loads a
    passage and again after.

    Kills: a reader that makes neither check, which hands eng.user the passage; and a hidden
    passage answered with anything a missing one lacks, such as its connector type.
    """
    keys = shared_surfaces.keys
    async with shared_surfaces.serve() as served:
        body = {"query": EMPLOYEES_CANARY, **SEARCH_CONTROLS}
        search = await served.http(bearer(keys[HR_USER]), HttpRequest("POST", SEARCH_PATH, body))
        evidence_id = next(
            item["evidence_id"]
            for item in search.json()["items"]
            if EMPLOYEES_CANARY in _tokens(json.dumps(item))
        )
        reads: dict[tuple[str, str], tuple[httpx.Response, McpAnswer]] = {}
        for key_name, read_id in (
            (HR_USER, evidence_id),
            (ENG_USER, evidence_id),
            (ENG_USER, RANDOM_EVIDENCE),
        ):
            authorization = bearer(keys[key_name])
            path = f"{EVIDENCE_PATH}/{quote(read_id, safe='')}"
            async with served.session(authorization) as session:
                reads[key_name, read_id] = (
                    await served.http(authorization, HttpRequest("GET", path)),
                    await session.call(ToolCall(EVIDENCE_TOOL, {"items": [{"chunk_id": read_id}]})),
                )

    response, answer = reads.pop((HR_USER, evidence_id))
    assert http_outcome(response) is AccessOutcome.ALLOWED
    passage, shown = response.json(), _shown_evidence(answer)
    assert (passage["evidence_id"], shown["chunk_id"]) == (evidence_id, evidence_id)
    fields = ("document_id", "document_version_id", "text")
    assert [passage[name] for name in fields] == [shown[name] for name in fields]
    assert EMPLOYEES_CANARY in _tokens(passage["text"])
    for (_, read_id), (response, answer) in reads.items():
        assert response.status_code == 404, read_id
        assert envelope(response) == NOT_FOUND, read_id
        assert _shown_evidence(answer) == {"chunk_id": read_id, "availability": "unavailable"}
    hidden, missing = (_without_ids(answer, read_id) for (_, read_id), (_, answer) in reads.items())
    assert hidden == missing


async def _data_tools(session: McpSession) -> list[str]:
    """Return every listed tool that reads a tenant's data."""
    return [name for name in await session.tool_names() if name not in CALLER_ONLY_TOOLS]


@pytest.mark.parametrize("key_name", TENANT_A_KEYS)
async def test_forged_tenant_argument_is_not_found(
    shared_surfaces: Surfaces, key_name: str
) -> None:
    """A CANARY-TENANT-A key naming another tenant is not found on every data tool and on HTTP.

    CANARY-TENANT-B and a tenant that does not exist answer alike. Every data tool the
    session lists answers the not-found text, before the tool checks its own arguments, and
    the search route answers 404.

    Kills: a data tool that trusts its ``tenant_id`` argument, or that answers another
    tenant unlike a missing one; HTTP trusting ``X-Tenant-Id``.
    """
    authorization = bearer(shared_surfaces.keys[key_name])
    named = (TENANT_B, MISSING_TENANT)

    async with shared_surfaces.serve() as served, served.session(authorization) as session:
        tools = await _data_tools(session)
        answers = {
            (tool, tenant): await session.call(ToolCall(tool, {"tenant_id": tenant}))
            for tool in tools
            for tenant in named
        }
        responses = [
            await served.http(
                authorization,
                HttpRequest("POST", SEARCH_PATH, {"query": "CANARY"}, {"X-Tenant-Id": tenant}),
            )
            for tenant in named
        ]

    assert SEARCH_TOOL in tools
    assert {call: answer.texts for call, answer in answers.items()} == dict.fromkeys(
        answers, (NOT_FOUND_TEXT,)
    )
    assert [http_outcome(response) for response in responses] == [AccessOutcome.NOT_FOUND] * 2


@pytest.mark.parametrize("field", list(FORGED_IDENTITY))
async def test_forged_identity_arguments_are_refused(
    shared_surfaces: Surfaces, shared_world: InProcessWorld, field: str
) -> None:
    """A search that names an identity is refused by both schemas, and nothing is searched.

    Kills: a relaxed ``additionalProperties`` on the tool or an HTTP search body that
    ignores unknown fields, either of which runs the search as the caller anyway, which
    embeds the query and reads Qdrant.
    """
    authorization = bearer(shared_world.keys[HR_USER])
    body = {"query": "CANARY-EMPLOYEES", field: FORGED_IDENTITY[field], **SEARCH_CONTROLS}

    async with shared_surfaces.serve() as served, served.session(authorization) as session:
        response = await served.http(authorization, HttpRequest("POST", SEARCH_PATH, body))
        answer = await session.call(ToolCall(SEARCH_TOOL, body))

    assert (http_outcome(response), mcp_outcome(answer)) == (ArgumentsOutcome.INVALID,) * 2
    assert "do not match the tool schema" in answer.texts[0]
    assert shared_world.retrieval_reads() == 0


@pytest.mark.parametrize(
    ("tenant", "message"),
    [
        pytest.param(f" {TENANT_A} ", TENANT_ID_CHARACTER_MESSAGE, id="padded"),
        pytest.param(f"{TENANT_A}\u00a0", TENANT_ID_CHARACTER_MESSAGE, id="no-break-space"),
        pytest.param(f"{TENANT_A}\u200b", TENANT_ID_CHARACTER_MESSAGE, id="zero-width-space"),
        pytest.param("*", "tenant_id must name one tenant, not *", id="wildcard"),
        pytest.param("T" * 129, "tenant_id must be at most 128 characters", id="over-long"),
        pytest.param("__platform__", TENANT_ID_MESSAGE, id="platform"),
        pytest.param("Z\u00fcrich", TENANT_ID_MESSAGE, id="non-ascii"),
    ],
)
async def test_malformed_tenant_is_refused_alike_on_both_surfaces(
    shared_surfaces: Surfaces, tenant: str, message: str
) -> None:
    """A tenant ID no tenant can have is invalid on both surfaces, with one message.

    HTTP takes it in the query string. Three of the cases print like CANARY-TENANT-A, the
    caller's own tenant.

    Kills: a transport that strips a padded tenant or ignores the refused character, which
    searches the caller's own tenant; a transport that looks the tenant up and answers not
    found; a transport with a tenant text of its own.
    """
    authorization = bearer(shared_surfaces.keys[HR_USER])
    body = {"query": "CANARY-RECRUITING", **SEARCH_CONTROLS}
    request = HttpRequest("POST", SEARCH_PATH, body, params={"tenant_id": tenant})

    async with shared_surfaces.serve() as served, served.session(authorization) as session:
        response = await served.http(authorization, request)
        answer = await session.call(ToolCall(SEARCH_TOOL, {**body, "tenant_id": tenant}))

    assert (http_outcome(response), mcp_outcome(answer)) == (ArgumentsOutcome.INVALID,) * 2
    assert envelope(response)["message"] == message
    assert answer.texts == (message,)
