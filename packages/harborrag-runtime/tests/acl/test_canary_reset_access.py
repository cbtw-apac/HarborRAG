"""After a reset into real stores, each key reads exactly what the corpus grants.

One live canary world serves the whole module, because no test here changes it. Searches
run the production retrieval engine over points the release path wrote, and reads by ID
read the chunk artifacts the release path stored. The EMPLOYEES canary document was released in
two versions, so the stale point of the first one is in Qdrant and only the query-time
checks hide it.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import replace

import pytest

from harborrag_core.contracts.reader import (
    EvidenceReadItem,
    EvidenceReadRequest,
    EvidenceReadSelector,
    RetrievalRequest,
    SourceListRequest,
)
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.access_rules import Action, LocatedResources, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    STALE_EMPLOYEES_TOKEN,
    TENANT_A,
    ExpectedAccess,
    canary_source_scope_id,
)
from harborrag_engine.security import AccessRequest, DropReason
from harborrag_runtime.testing.acl_live_world import LiveCanaryWorld
from harborrag_runtime.testing.chat_fakes import FakeChatFacade

pytestmark = [pytest.mark.acl, pytest.mark.asyncio(loop_scope="module")]

CANARY_TOKEN = re.compile(r"CANARY(?:-[A-Z]+)+")
"""A canary token, such as ``CANARY-EMPLOYEES``, matched whole."""
ALL_CANARIES = frozenset(source.canary for source in CANARY_CORPUS.sources)
DOCUMENTS_PER_SOURCE = 3
ECHOED = "<echoed>"
"""Stands for the ID a read echoes, so a hidden and a missing answer compare equal."""


def _tokens(text: str) -> set[str]:
    """Return every whole canary token in ``text``."""
    return set(CANARY_TOKEN.findall(text))


def _readable_scopes(expected: ExpectedAccess) -> set[str]:
    """Return the source scopes whose canary the key must find."""
    return {
        canary_source_scope_id(source.key)
        for source in CANARY_CORPUS.sources
        if source.canary in expected.must_find
    }


@pytest.fixture
def reset_world(shared_live_world: LiveCanaryWorld) -> LiveCanaryWorld:
    """Return the module's live world: no test here changes it."""
    return shared_live_world


@pytest.mark.parametrize("expected", CANARY_CORPUS.expected, ids=lambda item: item.key_name)
async def test_expected_access_holds_for_every_key_and_token(
    reset_world: LiveCanaryWorld, expected: ExpectedAccess
) -> None:
    """A key finds each canary token exactly when the corpus lets it read the token.

    A search also returns the key's other readable canaries, so only the searched token is
    compared with ``must_find``. No token the key must never find appears anywhere in the
    report, nor the stale EMPLOYEES token. Every result comes from a readable source, and every
    document of those sources comes back, the notes that hold no token included.

    Mutants killed: a sink that labels the TECH and EMPLOYEES documents with each other's source,
    so eng.user finds EMPLOYEES; the project arm dropped from the vector access filter, so
    eng.user loses the internal engineering canary; both checks of the active version off,
    which returns the stale EMPLOYEES point.
    """
    scopes = _readable_scopes(expected)
    for token in sorted(ALL_CANARIES):
        report = await reset_world.search(expected.key_name, token)

        found = _tokens(repr(report))
        assert found & {token} == expected.must_find & {token}, token
        assert found & expected.never_find == set(), token
        assert STALE_EMPLOYEES_TOKEN not in found, token
        assert {result.metadata["source_scope_id"] for result in report.results} == scopes
        assert len(report.results) == DOCUMENTS_PER_SOURCE * len(scopes), token


async def test_superseded_employees_version_is_dropped_and_counted_over_real_stores(
    reset_world: LiveCanaryWorld,
) -> None:
    """The stale EMPLOYEES point stays in Qdrant, yet hr.user never reads it in any way.

    The search finds the current EMPLOYEES canary, counts the stale candidate once and records one
    final-check drop for it, the only drop the test sees. Reading the stale chunk by ID
    answers as a missing ID does.

    Mutants killed: both checks of the active version off, which returns the stale EMPLOYEES text
    next to the current one; the shared world handed to each test with its recorders
    still holding the drops of the searches earlier tests ran.
    """
    stale = [
        point
        for point in await reset_world.points(TENANT_A)
        if STALE_EMPLOYEES_TOKEN in _tokens(str(point.payload["content"]))
    ]

    report = await reset_world.search("hr.user", STALE_EMPLOYEES_TOKEN)

    assert len(stale) == 1
    assert STALE_EMPLOYEES_TOKEN not in _tokens(repr(report))
    assert "CANARY-EMPLOYEES" in _tokens(repr(report))
    assert report.diagnostics.stale_candidates == 1
    assert reset_world.drops == [{DropReason.NOT_ACTIVE: 1}]
    hidden = await _read(reset_world, "hr.user", str(stale[0].payload["chunk_id"]))
    assert hidden == await _read(reset_world, "hr.user", f"random_{secrets.token_hex(8)}")
    assert hidden.availability == "unavailable"


async def _reader(reset_world: LiveCanaryWorld, key_name: str) -> AccessContext:
    """Return the access a key's read by ID runs with, as a transport builds it."""
    caller = await reset_world.caller(key_name)
    return await reset_world.access.check_request(caller, AccessRequest(Action.READ_DOCUMENT))


async def _read(reset_world: LiveCanaryWorld, key_name: str, chunk_id: str) -> EvidenceReadItem:
    """Read one chunk by ID as a key and return its item with the echoed ID replaced."""
    response = await reset_world.knowledge.read_evidence(
        EvidenceReadRequest(await _reader(reset_world, key_name), (EvidenceReadSelector(chunk_id),))
    )
    (item,) = response.items
    return replace(item, chunk_id=ECHOED)


async def _canary_chunks(reset_world: LiveCanaryWorld) -> dict[str, str]:
    """Return the chunk ID of each source's current canary document, by canary token."""
    chunks: dict[str, str] = {}
    for tenant in CANARY_CORPUS.tenants:
        for point in await reset_world.points(tenant.tenant_id):
            chunks.update(
                (token, str(point.payload["chunk_id"]))
                for token in _tokens(str(point.payload["content"])) & ALL_CANARIES
            )
    return chunks


@pytest.mark.parametrize("expected", CANARY_CORPUS.expected, ids=lambda item: item.key_name)
async def test_by_id_reads_and_source_listing_hold_for_every_key(
    reset_world: LiveCanaryWorld, expected: ExpectedAccess
) -> None:
    """A key reads a source's canary chunk by ID exactly when it may read the source.

    A readable chunk comes back with its text from the stored chunk artifacts. Any other
    answers as an ID that does not exist. The key's source listing names its readable
    scopes only.

    Mutants killed: the final check skipped on a read by ID, which gives hr.user the TECH
    text; a source listing that ignores the caller's scope.
    """
    chunks = await _canary_chunks(reset_world)
    missing = await _read(reset_world, expected.key_name, f"random_{secrets.token_hex(8)}")
    for token, chunk_id in sorted(chunks.items()):
        item = await _read(reset_world, expected.key_name, chunk_id)

        if token in expected.must_find:
            assert item.availability == "available", token
            assert token in _tokens(str(item.text)), token
        else:
            assert item == missing, token
    listing = await reset_world.knowledge.list_sources(
        SourceListRequest(await _reader(reset_world, expected.key_name))
    )

    assert set(chunks) == ALL_CANARIES
    assert {source.source_scope_id for source in listing.sources} == _readable_scopes(expected)


async def test_runtime_searches_the_world_within_the_callers_scope(
    reset_world: LiveCanaryWorld,
) -> None:
    """The runtime handle's retrieval facade searches the world as the caller may.

    hr.user finds the EMPLOYEES canary and nothing outside the EMPLOYEES and RECRUITING sources, and the
    handle reads by ID through the world's own knowledge facade.

    Mutant killed: the runtime built over the default retrieval double, which finds no
    canary at all.
    """
    caller = await reset_world.caller("hr.user")
    access = await reset_world.access.check_request(caller, AccessRequest(Action.SEARCH))
    runtime = reset_world.runtime(FakeChatFacade())

    response = await runtime.retrieval.search(
        RetrievalRequest(access=access, query="CANARY-EMPLOYEES", top_k=50)
    )

    found = set(CANARY_TOKEN.findall(repr(response.results)))
    assert "CANARY-EMPLOYEES" in found
    assert found <= {"CANARY-EMPLOYEES", "CANARY-RECRUITING"}
    assert runtime.knowledge is reset_world.knowledge


async def test_reader_is_the_permission_store_the_access_check_reads(
    reset_world: LiveCanaryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that names a source makes its one ``locate`` lookup through ``reader``.

    Mutant killed: ``reader`` returning a reader of its own instead of the one the access
    service reads, so a test that counts or breaks reads through it changes nothing.
    """
    located: list[Narrowing] = []
    locate = reset_world.reader.locate

    async def counted(tenant_id: TenantId, narrowing: Narrowing) -> LocatedResources:
        located.append(narrowing)
        return await locate(tenant_id, narrowing)

    monkeypatch.setattr(reset_world.reader, "locate", counted)
    tech = reset_world.last_reset.source_ids["tech"]

    report = await reset_world.search(
        "eng.user", "CANARY-TECH", narrowing=Narrowing(source_ids=frozenset({tech}))
    )

    assert len(located) == 1
    assert "CANARY-TECH" in _tokens(repr(report.results))


def _recorded(reset_world: LiveCanaryWorld) -> dict[str, int]:
    """Return how much each recorder of the world holds."""
    return {
        "drops": len(reset_world.drops),
        "embed.inputs": len(reset_world.embed.inputs),
        "embed.requests": len(reset_world.embed.requests),
        "parser.calls": reset_world.parser.calls,
    }


async def test_reset_recorders_empties_every_recorder_of_the_world(
    reset_world: LiveCanaryWorld,
) -> None:
    """After a search and a parse, ``reset_recorders`` leaves nothing recorded anywhere.

    The module's tests share one world, which is reset before each test, so a test that
    reads a recorder sees only its own calls. The stores keep their points.

    Mutant killed: a reset that leaves one recorder behind: the drops, either list of the
    embedder, or the parser's call count.
    """
    await reset_world.search("hr.user", STALE_EMPLOYEES_TOKEN)
    reset_world.parser.parse(RawDocument("note", "canary", "A note.", "text/plain"))
    points = len(await reset_world.points(TENANT_A))
    before = _recorded(reset_world)

    reset_world.reset_recorders()

    assert all(before.values()), before
    assert _recorded(reset_world) == dict.fromkeys(before, 0)
    assert len(await reset_world.points(TENANT_A)) == points
