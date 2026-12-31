"""Reads by project and by evidence ID, and a session's messages, answer only what the key may read.

The app runs in the test's own event loop over the canary search world, whose permission
store backs both the key check and the access check. The connection service runs over fakes
that hold one connection per canary source, its ID that source's ID. Each security test
names the mutant it kills.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest
import pytest_asyncio
from app_test_access import NOT_FOUND, FakeMonotonic, bearer, canary_admin, canary_client, envelope
from app_test_fixtures import MockAppService
from httpx import AsyncClient, Response

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.base import utc_now
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.project import Project
from harborrag_core.ports.conversation import ConversationIdentity, ConversationMessage
from harborrag_core.schemas.ids import ProjectId, TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.access_rules import Action, Narrowing, scope_for
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    CanaryDocument,
    canary_document_id,
    canary_source_id,
    canary_version_id,
)
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.security.access_service import AccessRequest
from harborrag_runtime.testing.acl_world import (
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_chunk_id,
    canary_search_world,
)
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = [
    pytest.mark.graybox,
    pytest.mark.acl,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

RANDOM_PROJECT = "prj_random"
"""A project ID that no tenant has."""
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
"""Every tenant, project and source a refusal could name."""
SESSIONS_PATH = "/v1/chat/sessions"
CHAT_PATH = "/v1/chat/completions"
QUESTION = "Which notes does each source hold?"
"""A question that names no canary, because the listing shows it whatever the grants."""
CITE_EVERY_PASSAGE = "Every note: " + " ".join(f"[{n}]" for n in range(1, 7))
"""An answer of the fake chat model that cites each of the six passages hr.user reads."""
EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
RECRUITING_CANARY = "CANARY-RECRUITING"
EMPLOYEES_DOCUMENT_ID = str(
    canary_document_id(
        next(
            document
            for document in CANARY_CORPUS.documents
            if document.source_key == "employees" and document.name == CANARY_DOCUMENT_NAME
        )
    )
)
PAST_THE_ACCESS_CACHE = 61.0
"""Seconds that outlast the access service's 60-second cache of a caller's grants."""
QUOTING_ANSWER = f"The first answer quotes {EMPLOYEES_CANARY} {CITE_EVERY_PASSAGE}."
"""An answer of the fake chat model whose text, not only its citations, holds the EMPLOYEES canary."""
FOLLOW_UP = "And which of them are notes?"
"""A later question that names no canary."""
SECOND_QUESTION = "Which note is the newest?"
PRE_ACL_ANSWER = "PRE-ACL-ANSWER"
"""A token only the answer stored before access control holds."""
CURRENT_ANSWER = "Stored under the current scope."
EVIDENCE_PATH = "/v1/evidence"
SEARCH_PATH = "/v1/search"
RANDOM_EVIDENCE_ID = "chk_random"
"""An evidence ID that no tenant has."""
CANARY_KEYS = tuple(key.name for key in CANARY_CORPUS.keys)
LEAK_TOKENS = frozenset(
    {*(source.canary for source in CANARY_CORPUS.sources), STALE_EMPLOYEES_TOKEN}
)
"""Every canary token and the superseded EMPLOYEES version's token."""
SIGNED_URI = "https://rustfs.example.test/artifacts/k?X-Amz-Signature=abc&X-Amz-Credential=c"
"""A presigned object-store link, as an ingested locator could hold one."""
S3_URI = "s3://canary-artifacts/chunks/tech.jsonl"
"""An object-store address, which a citation never shows."""
OBJECT_STORE_MARKERS = ("X-Amz-Signature", "X-Amz-Credential", "s3://", "file://")
"""Text that only an object-store address or a presigned link holds."""
LINKED_CORPUS = replace(
    CANARY_CORPUS,
    sources=tuple(
        replace(source, citation_uri={"employees": SIGNED_URI, "tech": S3_URI}.get(source.key))
        for source in CANARY_CORPUS.sources
    ),
)
"""The canary corpus whose EMPLOYEES chunks cite ``SIGNED_URI`` and whose TECH chunks cite ``S3_URI``."""
SHARED_IDEMPOTENCY_KEY = "canary-shared-request-1"


def _canary_document(source_key: str) -> CanaryDocument:
    """Return the canary document of a source."""
    return next(
        document
        for document in CANARY_CORPUS.documents
        if document.source_key == source_key and document.name == CANARY_DOCUMENT_NAME
    )


def _canary_chunk(source_key: str, version: int | None = None) -> str:
    """Return the chunk ID of a version of a source's canary document; the active one by default."""
    document = _canary_document(source_key)
    return canary_chunk_id(document, version or document.superseded_versions + 1)


class _PickerApp(MockAppService):
    """The app service double whose connection service runs over the given fakes.

    Args:
        connections: Connection service and stores the picker reads.
    """

    def __init__(self, connections: ConnectionWorld) -> None:
        super().__init__()
        self.connection_service = connections.service
        self.access_requests: list[AccessRequest] = []

    async def authorize(self, caller: CallerAccess, request: AccessRequest) -> AccessContext:
        """Record the access request, then check it as the application service does."""
        self.access_requests.append(request)
        return await super().authorize(caller, request)


async def _canary_connections() -> ConnectionWorld:
    """Return a connection service holding every canary project and one row per source."""
    connections = connection_world(
        [
            Project(
                id=project.key,
                name=project.display_name,
                collection=project.key,
                tenant_id=project.tenant_id,
            )
            for project in CANARY_CORPUS.projects
        ]
    )
    for source in CANARY_CORPUS.sources:
        await connections.control_plane.connections.put(
            Connection(
                id=str(canary_source_id(source.key)),
                tenant_id=CANARY_CORPUS.project(source.project_key).tenant_id,
                project_id=source.project_key,
                connection_id=source.key,
                source_key=f"{source.project_key}/{source.key}",
                source_type="jira",
                name=f"{source.key} tickets",
            )
        )
    return connections


@pytest.fixture
def clock() -> FakeMonotonic:
    """Return the clock of the world's access cache, which moves only when a test advances it."""
    return FakeMonotonic()


@pytest_asyncio.fixture
async def world(clock: FakeMonotonic) -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on an embedded Qdrant, its access cache on ``clock``."""
    async with canary_search_world(monotonic=clock) as opened:
        yield opened


@pytest_asyncio.fixture
async def service() -> _PickerApp:
    """Return the app service the client serves, over the canary connections."""
    return _PickerApp(await _canary_connections())


@pytest_asyncio.fixture
async def client(world: CanarySearchWorld, service: _PickerApp) -> AsyncIterator[AsyncClient]:
    """Yield a client of the app over ``world`` and ``service``."""
    async with canary_client(world, service, admin=canary_admin(world)) as opened:
        yield opened


@pytest_asyncio.fixture
async def linked_world() -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world of ``LINKED_CORPUS`` on an embedded Qdrant."""
    async with canary_search_world(corpus=LINKED_CORPUS) as opened:
        yield opened


@pytest_asyncio.fixture
async def linked_client(
    linked_world: CanarySearchWorld, service: _PickerApp
) -> AsyncIterator[AsyncClient]:
    """Yield a client of the app over ``linked_world`` and ``service``."""
    async with canary_client(linked_world, service, admin=canary_admin(linked_world)) as opened:
        yield opened


async def _picker(
    client: AsyncClient, world: CanarySearchWorld, key_name: str, project_id: str
) -> Response:
    """Ask the connection picker for ``project_id`` with the corpus key ``key_name``."""
    return await client.get(
        f"/v1/projects/{project_id}/connections", headers=bearer(world.keys[key_name])
    )


async def _listed(client: AsyncClient, world: CanarySearchWorld, key_name: str) -> set[str]:
    """Return the connection IDs the picker lists to ``key_name`` in the canary project."""
    response = await _picker(client, world, key_name, PROJECT_A)
    assert response.status_code == 200, response.text
    return {item["connection_id"] for item in response.json()["items"]}


@pytest.mark.asyncio
async def test_picker_lists_only_covered_connections(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """Each key sees the connections of the canary project whose source its grants cover.

    hr.user holds the EMPLOYEES and RECRUITING sources, eng.user the technical one, and acl.admin the
    whole tenant.

    Mutants killed: the old permission-snapshot check, which lists nothing for a ``user:``
    principal; no filter at all, which lists all four connections to every key.
    """
    assert await _listed(client, world, "hr.user") == {"employees", "recruiting"}
    assert await _listed(client, world, "eng.user") == {"tech"}
    assert await _listed(client, world, "acl.admin") == {
        "employees",
        "recruiting",
        "tech",
        "finance",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "project_id",
    [PROJECT_INTERNAL, PROJECT_B, RANDOM_PROJECT],
    ids=["internal_eng_for_hr", "tenantb", "random"],
)
async def test_bypass_picker_on_an_ungranted_or_unknown_project_is_identical_404(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp, project_id: str
) -> None:
    """A project outside hr.user's grants, in another tenant or unknown answers one 404.

    The envelope names nothing, so it cannot tell a project that exists from one that
    does not. The access check refuses it, narrowed to the named project.

    Mutants killed: the project looked up before the access check narrows to it, whose
    "project … not found" message names the ID of a project the tenant lacks; the access
    check run without narrowing to the project.
    """
    response = await _picker(client, world, "hr.user", project_id)

    assert response.status_code == 404
    assert envelope(response) == NOT_FOUND
    assert {name for name in NAMES_ERRORS_MUST_NOT_HOLD if name in response.text} == set()
    assert service.access_requests == [
        AccessRequest(
            Action.SEARCH,
            TenantId(TENANT_A),
            Narrowing(project_ids=frozenset({ProjectId(project_id)})),
        )
    ]
    assert world.raw_calls == []
    assert world.embed_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "project_id",
    ["p" * 129, "%1C", "-leading-dash"],
    ids=["too_long", "separator", "leading_dash"],
)
async def test_a_project_id_no_project_can_have_is_not_found_without_a_lookup(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp, project_id: str
) -> None:
    """An ID outside a search's ``project_ids`` rule gets the one 404 before the access check.

    Mutants killed: the ID passed to the permission store's lookup, up to the server's URL
    limit; and a 422, which breaks clients of the earlier release that read a 404.
    """
    response = await _picker(client, world, "hr.user", project_id)

    assert response.status_code == 404, response.text
    assert envelope(response) == NOT_FOUND
    assert service.access_requests == []
    assert world.raw_calls == []


async def _session(client: AsyncClient, world: CanarySearchWorld, key_name: str) -> str:
    """Start a session over the key's whole scope and return its ID."""
    created = await client.post(SESSIONS_PATH, json={}, headers=bearer(world.keys[key_name]))
    assert created.status_code == 201, created.text
    return str(created.json()["session_id"])


async def _ask(
    client: AsyncClient, world: CanarySearchWorld, key_name: str, session_id: str
) -> dict[str, Any]:
    """Ask ``QUESTION`` in the session and return the completion."""
    response = await client.post(
        CHAT_PATH,
        json={"session_id": session_id, "message": QUESTION, "mode": "instant"},
        headers=bearer(world.keys[key_name]),
    )
    assert response.status_code == 200, response.text
    completion: dict[str, Any] = response.json()
    return completion


async def _messages(
    client: AsyncClient, world: CanarySearchWorld, key_name: str, session_id: str
) -> Response:
    """Read the session's messages with the corpus key ``key_name``."""
    return await client.get(
        f"{SESSIONS_PATH}/{session_id}/messages", headers=bearer(world.keys[key_name])
    )


def _cited_documents(message: dict[str, Any]) -> set[str]:
    """Return the document IDs a listed message cites."""
    return {str(citation["document_id"]) for citation in message["citations"]}


def _stored(
    message_id: str, role: str, content: str, *, access_fingerprint: str | None = None
) -> ConversationMessage:
    """Return a stored message; an answer cites the EMPLOYEES canary, its snippet holding the token."""
    citations = [
        {
            "n": 1,
            "chunk_id": "chk_employees",
            "document_id": EMPLOYEES_DOCUMENT_ID,
            "title": "EMPLOYEES canary",
            "snippet": EMPLOYEES_CANARY,
        }
    ]
    return ConversationMessage(
        message_id=message_id,
        role="assistant" if role == "assistant" else "user",
        content=content,
        created_at=utc_now(),
        citations_json=json.dumps(citations) if role == "assistant" else None,
        access_fingerprint=access_fingerprint,
    )


@pytest.mark.asyncio
async def test_messages_show_answers_produced_under_the_current_scope(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp
) -> None:
    """hr.user reads its own answer back whole: its text, its EMPLOYEES citation and ``redacted`` false.

    Mutant killed: the turn's fingerprint not stored with the answer, so it reads back as
    an answer written before access control and is redacted.
    """
    service.chat.answer = CITE_EVERY_PASSAGE
    session_id = await _session(client, world, "hr.user")
    completion = await _ask(client, world, "hr.user", session_id)

    response = await _messages(client, world, "hr.user", session_id)

    assert response.status_code == 200, response.text
    answer, question = response.json()["items"]
    assert (answer["message_id"], answer["content"], answer["redacted"]) == (
        completion["completion_id"],
        completion["answer"],
        False,
    )
    assert answer["citations"] == completion["citations"]
    assert EMPLOYEES_DOCUMENT_ID in _cited_documents(answer)
    assert EMPLOYEES_CANARY in response.text
    assert (question["role"], question["content"], question["redacted"]) == (
        "user",
        QUESTION,
        False,
    )


@pytest.mark.asyncio
async def test_messages_redact_answers_after_a_grant_change(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp, clock: FakeMonotonic
) -> None:
    """After HR loses EMPLOYEES and the access cache expires, hr.user's earlier answer reads back empty.

    The question stays, and the answer keeps its place with no text, no citations and
    ``redacted`` true. The same question asked after the change is answered and shown whole.

    Mutants killed: the fingerprint not compared, so only answers written before access
    control are redacted; a redacted answer that keeps its citations.
    """
    service.chat.answer = CITE_EVERY_PASSAGE
    session_id = await _session(client, world, "hr.user")
    before = await _ask(client, world, "hr.user", session_id)
    granted = await _messages(client, world, "hr.user", session_id)

    world.store.revoke_grant("HR", "employees")
    clock.advance(PAST_THE_ACCESS_CACHE)
    after = await _ask(client, world, "hr.user", session_id)
    response = await _messages(client, world, "hr.user", session_id)

    assert EMPLOYEES_CANARY in granted.text
    assert response.status_code == 200, response.text
    newest, second_question, earlier, first_question = response.json()["items"]
    assert (newest["message_id"], newest["content"], newest["redacted"]) == (
        after["completion_id"],
        after["answer"],
        False,
    )
    assert newest["citations"] == after["citations"] != []
    assert (earlier["message_id"], earlier["content"], earlier["citations"]) == (
        before["completion_id"],
        "",
        [],
    )
    assert earlier["redacted"] is True
    assert [first_question["content"], second_question["content"]] == [QUESTION, QUESTION]
    assert EMPLOYEES_CANARY not in response.text
    assert EMPLOYEES_DOCUMENT_ID not in response.text
    assert RECRUITING_CANARY in response.text


@pytest.mark.asyncio
async def test_messages_written_before_acl_are_redacted(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp
) -> None:
    """An answer stored with no fingerprint, as every answer before 2.1.0 was, reads back redacted.

    The answer stored next to it under hr.user's current fingerprint reads back whole, and
    both questions stay.

    Mutant killed: a missing fingerprint treated as a match, which shows every answer
    written before access control to the owner of its session.
    """
    session_id = await _session(client, world, "hr.user")
    caller = await world.caller("hr.user")
    current = scope_for(caller.grants, TenantId(TENANT_A)).fingerprint()
    owner = ConversationIdentity(
        TENANT_A, caller.caller.principal_id, session_id, str(world.store.user_id("hr.user"))
    )
    await service.conversations.append_messages(
        owner,
        (
            _stored("msg_q1", "user", QUESTION),
            _stored("msg_a1", "assistant", f"Stored before access control: {EMPLOYEES_CANARY}."),
            _stored("msg_q2", "user", QUESTION),
            _stored(
                "msg_a2", "assistant", "Stored under the current scope.", access_fingerprint=current
            ),
        ),
    )

    response = await _messages(client, world, "hr.user", session_id)

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [(item["message_id"], item["content"], item["redacted"]) for item in items] == [
        ("msg_a2", "Stored under the current scope.", False),
        ("msg_q2", QUESTION, False),
        ("msg_a1", "", True),
        ("msg_q1", QUESTION, False),
    ]
    assert _cited_documents(items[0]) == {EMPLOYEES_DOCUMENT_ID}
    assert items[2]["citations"] == []
    assert response.text.count(EMPLOYEES_CANARY) == 1


@pytest.mark.asyncio
async def test_another_callers_session_messages_are_not_found(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp
) -> None:
    """eng.user reading hr.user's session gets the one 404 an unknown session gets.

    hr.user reads the same session. The 404 names nothing and holds none of its text.

    Mutants killed: the session lookup answering its own message, such as "Conversation
    session was not found"; the messages read without the ownership check, which answers
    200 with an empty page; sessions and messages keyed by tenant and session only, which
    lets eng.user read hr.user's session.
    """
    service.chat.answer = CITE_EVERY_PASSAGE
    session_id = await _session(client, world, "hr.user")
    await _ask(client, world, "hr.user", session_id)

    own = await _messages(client, world, "hr.user", session_id)
    foreign = await _messages(client, world, "eng.user", session_id)
    unknown = await _messages(client, world, "eng.user", "ses_missing")

    assert own.status_code == 200, own.text
    assert [item["content"] for item in own.json()["items"]][1] == QUESTION
    for response in (foreign, unknown):
        assert response.status_code == 404
        assert envelope(response) == NOT_FOUND
    assert session_id not in foreign.text
    assert QUESTION not in foreign.text
    assert EMPLOYEES_CANARY not in foreign.text


async def _follow_up(client: AsyncClient, world: CanarySearchWorld, session_id: str) -> None:
    """Ask ``FOLLOW_UP`` as hr.user in classic mode, so the scope check reads the history too."""
    response = await client.post(
        CHAT_PATH,
        json={"session_id": session_id, "message": FOLLOW_UP, "mode": "classic"},
        headers=bearer(world.keys["hr.user"]),
    )
    assert response.status_code == 200, response.text


def _last_prompts(service: _PickerApp) -> tuple[str, str]:
    """Return the text of the last scope-check prompt and of the last answer prompt."""
    gate, answer = service.chat.gate_requests[-1], service.chat.requests[-1]
    return (
        "\n".join(str(message.content) for message in gate.messages),
        "\n".join(str(message.content) for message in answer.messages),
    )


@pytest.mark.asyncio
async def test_new_turn_prompt_leaves_out_answers_made_before_a_grant_change(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp, clock: FakeMonotonic
) -> None:
    """After HR loses EMPLOYEES, a new turn in the session sends the model none of the earlier answer.

    hr.user's first answer quotes the EMPLOYEES canary. HR then loses its EMPLOYEES grant, the access
    cache expires, and hr.user asks again in classic mode. Neither the scope check nor the
    answer prompt holds the earlier answer or the canary. The answer prompt leaves the
    earlier question out too, because a question alone breaks the order of turns.

    Mutants killed: the history read without the fingerprint check, which replays the
    earlier answer, EMPLOYEES text included, to the model; and the question sent without it.
    """
    service.chat.answer = QUOTING_ANSWER
    session_id = await _session(client, world, "hr.user")
    first = await _ask(client, world, "hr.user", session_id)

    world.store.revoke_grant("HR", "employees")
    clock.advance(PAST_THE_ACCESS_CACHE)
    await _follow_up(client, world, session_id)

    gate_prompt, answer_prompt = _last_prompts(service)
    for prompt in (gate_prompt, answer_prompt):
        assert EMPLOYEES_CANARY not in prompt
        assert first["answer"] not in prompt
        assert FOLLOW_UP in prompt
    assert QUESTION not in answer_prompt
    assert RECRUITING_CANARY in answer_prompt


@pytest.mark.asyncio
async def test_new_turn_prompt_replays_answers_made_under_the_same_scope(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp, clock: FakeMonotonic
) -> None:
    """With hr.user's grants unchanged, a new turn sends the model the earlier answer whole.

    The positive control of the revocation test: the same turns and the same clock, with no
    revocation.

    Mutant killed: every stored answer left out of the prompt, which hides the
    conversation from the model in every session.
    """
    service.chat.answer = QUOTING_ANSWER
    session_id = await _session(client, world, "hr.user")
    first = await _ask(client, world, "hr.user", session_id)

    clock.advance(PAST_THE_ACCESS_CACHE)
    await _follow_up(client, world, session_id)

    for prompt in _last_prompts(service):
        assert first["answer"] in prompt
        assert QUESTION in prompt


@pytest.mark.asyncio
async def test_new_turn_prompt_leaves_out_answers_written_before_acl(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp
) -> None:
    """An answer stored with no fingerprint never reaches the model in a later turn.

    The exchange stored after it under hr.user's current fingerprint does.

    Mutant killed: a missing fingerprint treated as a match, which replays every answer
    written before access control to the model.
    """
    session_id = await _session(client, world, "hr.user")
    caller = await world.caller("hr.user")
    current = scope_for(caller.grants, TenantId(TENANT_A)).fingerprint()
    owner = ConversationIdentity(
        TENANT_A, caller.caller.principal_id, session_id, str(world.store.user_id("hr.user"))
    )
    await service.conversations.append_messages(
        owner,
        (
            _stored("msg_q1", "user", QUESTION),
            _stored("msg_a1", "assistant", f"Stored before access control: {PRE_ACL_ANSWER}."),
            _stored("msg_q2", "user", SECOND_QUESTION),
            _stored("msg_a2", "assistant", CURRENT_ANSWER, access_fingerprint=current),
        ),
    )

    await _follow_up(client, world, session_id)

    gate_prompt, answer_prompt = _last_prompts(service)
    for prompt in (gate_prompt, answer_prompt):
        assert PRE_ACL_ANSWER not in prompt
        assert CURRENT_ANSWER in prompt
        assert SECOND_QUESTION in prompt
    assert QUESTION not in answer_prompt


async def _evidence(
    client: AsyncClient, world: CanarySearchWorld, key_name: str, evidence_id: str
) -> Response:
    """Read one evidence item by ID with the corpus key ``key_name``."""
    return await client.get(f"{EVIDENCE_PATH}/{evidence_id}", headers=bearer(world.keys[key_name]))


def _store_calls(world: CanarySearchWorld) -> Counter[str]:
    """Return a copy of the permission store's call counts, by method."""
    return Counter(world.store.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence_id",
    [_canary_chunk("employees"), _canary_chunk("tenantb"), _canary_chunk("employees", version=1)],
    ids=["employees_chunk", "tenantb_chunk", "superseded_employees_chunk"],
)
async def test_bypass_evidence_by_id_outside_grants_matches_unknown(
    client: AsyncClient, world: CanarySearchWorld, evidence_id: str
) -> None:
    """eng.user reading a chunk outside its grants gets the 404 a random ID gets.

    The EMPLOYEES canary chunk, a TENANT-B chunk and the superseded EMPLOYEES version each answer the
    envelope of an unknown ID, hold no canary text and cost the permission store the same
    one lookup. The first read warms the key check's cache, so the two compared reads
    differ only in their ID.

    Mutants killed: the route answering 403, or a message naming the chunk, for a foreign
    ID; the final check skipped, which returns the chunk's text and labels.
    """
    await _evidence(client, world, "eng.user", RANDOM_EVIDENCE_ID)
    before = _store_calls(world)
    foreign = await _evidence(client, world, "eng.user", evidence_id)
    between = _store_calls(world)
    unknown = await _evidence(client, world, "eng.user", RANDOM_EVIDENCE_ID)

    for response in (foreign, unknown):
        assert response.status_code == 404
        assert envelope(response) == NOT_FOUND
    assert between - before == _store_calls(world) - between
    assert sum((between - before).values()) == 1
    assert {token for token in LEAK_TOKENS if token in foreign.text} == set()
    assert evidence_id not in foreign.text


@pytest.mark.asyncio
async def test_evidence_by_id_inside_grants_returns_text_and_a_safe_locator(
    linked_client: AsyncClient, linked_world: CanarySearchWorld
) -> None:
    """hr.user reads the EMPLOYEES canary chunk whole, and its presigned link is left out.

    Mutants killed: both sanitizing layers removed, the engine reader's and the response
    schema's, which returns the signature; the final check dropping a chunk the key may read.
    """
    document = _canary_document("employees")
    evidence_id = _canary_chunk("employees")

    response = await _evidence(linked_client, linked_world, "hr.user", evidence_id)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "evidence_id": evidence_id,
        "document_id": EMPLOYEES_DOCUMENT_ID,
        "document_version_id": str(canary_version_id(document, 2)),
        "text": document.text,
        "section_path": [CANARY_DOCUMENT_NAME],
        "citation": {"title": CANARY_DOCUMENT_NAME, "locator": {"source_element_ids": []}},
    }
    assert EMPLOYEES_CANARY in response.json()["text"]


@pytest.mark.asyncio
async def test_bypass_evidence_permission_store_down_is_503_no_text(
    client: AsyncClient, world: CanarySearchWorld
) -> None:
    """An unreadable permission store answers 503, never the 404 or the chunk.

    The first read warms the key check's cache, so the next one gets past it to the
    final check.

    Mutant killed: an outage answered as the not-found 404, which tells a caller nothing
    is there.
    """
    warm = await _evidence(client, world, "hr.user", _canary_chunk("employees"))
    assert warm.status_code == 200
    world.store.fail = True

    response = await _evidence(client, world, "hr.user", _canary_chunk("employees"))

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "dependency_unavailable"
    assert {token for token in LEAK_TOKENS if token in response.text} == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blank_id", ["%20", "%1C", "%1F"], ids=["space", "file_separator", "unit_separator"]
)
async def test_blank_evidence_id_is_refused_before_any_read(
    client: AsyncClient, world: CanarySearchWorld, blank_id: str
) -> None:
    """An ID that ``str.strip`` empties is a 422, before the key's scope reaches any store.

    The path pattern asks for one non-whitespace character, which the separators U+001C to
    U+001F pass, but ``strip`` removes them, as the evidence selector does.

    Mutants killed: the blank ID passed to the evidence reader, whose selector refuses it
    with an opaque 500; the route accepting a separator-only ID.
    """
    response = await _evidence(client, world, "hr.user", blank_id)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    assert world.raw_calls == []


URL_QUESTION = "CANARY-EMPLOYEES CANARY-TECH"
"""A query and question that reach the EMPLOYEES and TECH canaries for every key that may read them."""
TECH_CANARY = "CANARY-TECH"


def _readable(key_name: str) -> frozenset[str]:
    """Return the canary tokens the corpus key ``key_name`` must find."""
    return next(
        expected.must_find for expected in CANARY_CORPUS.expected if expected.key_name == key_name
    )


async def _search_reads(
    client: AsyncClient, world: CanarySearchWorld, key_name: str
) -> list[Response]:
    """Search for ``URL_QUESTION`` with room for every passage of the key."""
    return [
        await client.post(
            SEARCH_PATH,
            json={"query": URL_QUESTION, "top_k": 20},
            headers=bearer(world.keys[key_name]),
        )
    ]


async def _evidence_reads(
    client: AsyncClient, world: CanarySearchWorld, key_name: str
) -> list[Response]:
    """Read the EMPLOYEES and the TECH canary chunks by ID."""
    return [
        await _evidence(client, world, key_name, _canary_chunk("employees")),
        await _evidence(client, world, key_name, _canary_chunk("tech")),
    ]


async def _chat_reads(
    client: AsyncClient, world: CanarySearchWorld, key_name: str
) -> list[Response]:
    """Ask ``URL_QUESTION`` once, outside any session."""
    return [
        await client.post(
            CHAT_PATH,
            json={"message": URL_QUESTION, "mode": "instant"},
            headers=bearer(world.keys[key_name]),
        )
    ]


async def _history_reads(
    client: AsyncClient, world: CanarySearchWorld, key_name: str
) -> list[Response]:
    """Ask ``URL_QUESTION`` in a new session, then read the session's messages back."""
    headers = bearer(world.keys[key_name])
    created = await client.post(SESSIONS_PATH, json={}, headers=headers)
    assert created.status_code == 201, created.text
    session_id = str(created.json()["session_id"])
    asked = await client.post(
        CHAT_PATH,
        json={"session_id": session_id, "message": URL_QUESTION, "mode": "instant"},
        headers=headers,
    )
    history = await client.get(f"{SESSIONS_PATH}/{session_id}/messages", headers=headers)
    return [asked, history]


URL_READS: dict[str, Callable[[AsyncClient, CanarySearchWorld, str], Awaitable[list[Response]]]] = {
    "search": _search_reads,
    "evidence": _evidence_reads,
    "chat_completion": _chat_reads,
    "session_messages": _history_reads,
}
"""How each reading route is called: ``POST /v1/search``, ``GET /v1/evidence/{id}``,
``POST /v1/chat/completions`` and ``GET /v1/chat/sessions/{id}/messages``."""


def _links(body: object) -> Iterator[str]:
    """Yield every ``uri`` and ``url`` text a JSON body holds, at any depth."""
    if isinstance(body, dict):
        for key, value in body.items():
            if key in {"uri", "url"} and isinstance(value, str):
                yield value
            else:
                yield from _links(value)
    elif isinstance(body, list):
        for value in body:
            yield from _links(value)


def _is_bare_web_page(link: str) -> bool:
    """Whether ``link`` is an http or https page without query or fragment."""
    return link.startswith(("https://", "http://")) and "?" not in link and "#" not in link


@pytest.mark.asyncio
@pytest.mark.parametrize("key_name", CANARY_KEYS)
@pytest.mark.parametrize("route", list(URL_READS))
async def test_bypass_no_object_storage_url_in_any_response(
    linked_client: AsyncClient,
    linked_world: CanarySearchWorld,
    service: _PickerApp,
    route: str,
    key_name: str,
) -> None:
    """No reading route shows an object-store address or a presigned link to any key.

    The EMPLOYEES chunks cite a presigned link and the TECH chunks an ``s3://`` address. Search,
    evidence by ID, chat and a session's history show each link as an http or https page
    without query or fragment, or not at all, and never the object-store host.

    Each response still shows the canary text the key may read, cited or whole, so a failed
    request or an answer without citations does not pass. Only an evidence read of a source
    the key may not read is refused.

    Mutant killed: one route mapping the raw locator, such as the evidence route.
    """
    service.chat.answer = CITE_EVERY_PASSAGE
    responses = await URL_READS[route](linked_client, linked_world, key_name)
    text = "\n".join(response.text for response in responses)
    links = [link for response in responses for link in _links(response.json())]
    expected = _readable(key_name) & {EMPLOYEES_CANARY, TECH_CANARY}

    if route == "evidence":
        assert [response.status_code for response in responses] == [
            200 if token in expected else 404 for token in (EMPLOYEES_CANARY, TECH_CANARY)
        ]
    else:
        assert {response.status_code for response in responses} == {200}
        for response in responses:
            assert {token for token in expected if token not in response.text} == set()
    assert {token for token in expected if token not in text} == set()
    assert {marker for marker in OBJECT_STORE_MARKERS if marker in text} == set()
    assert {link for link in links if not _is_bare_web_page(link)} == set()
    assert "rustfs" not in text


@pytest.mark.asyncio
async def test_bypass_other_callers_cached_answer_never_returned(
    client: AsyncClient, world: CanarySearchWorld, service: _PickerApp
) -> None:
    """eng.user sending hr.user's ``Idempotency-Key`` and body gets an answer of its own.

    hr.user's answer cites the EMPLOYEES canary, and hr.user repeating the request replays it.
    eng.user's request, with the same key and body, is answered afresh from eng.user's
    grants and holds no EMPLOYEES text.

    Mutants killed: the stored answer keyed by tenant and key only, without the caller,
    which refuses eng.user or replays hr.user's answer to it.
    """
    service.chat.answer = CITE_EVERY_PASSAGE
    body = {"message": QUESTION, "mode": "instant"}

    def headers(key_name: str) -> dict[str, str]:
        return {**bearer(world.keys[key_name]), "Idempotency-Key": SHARED_IDEMPOTENCY_KEY}

    first = await client.post(CHAT_PATH, json=body, headers=headers("hr.user"))
    other = await client.post(CHAT_PATH, json=body, headers=headers("eng.user"))
    again = await client.post(CHAT_PATH, json=body, headers=headers("hr.user"))

    assert (first.status_code, other.status_code, again.status_code) == (200, 200, 200)
    assert [response.headers["Idempotency-Replayed"] for response in (first, other, again)] == [
        "false",
        "false",
        "true",
    ]
    assert EMPLOYEES_CANARY in first.text
    assert again.content == first.content
    assert other.json()["completion_id"] != first.json()["completion_id"]
    assert {token for token in LEAK_TOKENS - _readable("eng.user") if token in other.text} == set()
    assert TECH_CANARY in other.text


def test_evidence_openapi_documents_every_error() -> None:
    """The API docs show the evidence route as a protected document read, with every error.

    Mutants killed: the route published with another access class or action; its own 404
    text, which tells a client that a foreign passage answers like an unknown one, dropped;
    the 200's ``Cache-Control: no-store`` left undocumented; the path's length bounds
    dropped.
    """
    document = create_fastapi_app(ApiSettings(docs_enabled=True)).openapi()
    operation = document["paths"][f"{EVIDENCE_PATH}/{{evidence_id}}"]["get"]

    assert (operation["x-access"], operation["x-action"]) == ("protected", "read_document")
    assert operation["x-min-role"] == "reader"
    responses = operation["responses"]
    for status in ("401", "404", "422", "503", "504"):
        assert responses[status]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/Error"
        }, status
    assert "unknown or outside the key's grants" in responses["404"]["description"]
    assert "not_found" in responses["404"]["description"]
    assert responses["200"]["headers"]["Cache-Control"]["schema"] == {
        "type": "string",
        "const": "no-store",
    }
    [path_parameter] = [
        parameter for parameter in operation["parameters"] if parameter["in"] == "path"
    ]
    assert (path_parameter["schema"]["minLength"], path_parameter["schema"]["maxLength"]) == (
        1,
        256,
    )
