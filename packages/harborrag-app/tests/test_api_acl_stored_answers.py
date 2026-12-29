"""A stored chat answer is kept back once a document it cites can no longer be read.

No grant changes here, so every answer keeps the reader's scope fingerprint and only the
cited documents decide. The app runs in the test's own event loop over the canary search
world, whose permission store backs both the key check and the document lookup. Each
security test names the mutant it kills.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any

import pytest
import pytest_asyncio
from app_test_access import bearer, canary_admin, canary_client
from app_test_fixtures import MockAppService
from httpx import AsyncClient, Response

from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
from harborrag_core.security.canary_corpus import CANARY_DOCUMENT_NAME
from harborrag_runtime.testing.acl_world import CanarySearchWorld, canary_search_world

pytestmark = [
    pytest.mark.graybox,
    pytest.mark.acl,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
ANSWER = f"The answer quotes {EMPLOYEES_CANARY} " + " ".join(f"[{n}]" for n in range(1, 7))
"""An answer that quotes the EMPLOYEES canary and cites each of the six passages hr.user reads."""
UNCITED_ANSWER = "The answer cites nothing."
QUESTION = "Which notes does each source hold?"
FOLLOW_UP = "And which of them are notes?"
IDEMPOTENCY_KEY = "stored-answer-1"


@dataclass
class _Chat:
    """The chat routes as one corpus key uses them.

    Attributes:
        client: Client of the app.
        world: The canary world the app reads.
        service: The app service, whose chat model answers ``ANSWER``.
        key_name: The corpus key that asks and reads.
    """

    client: AsyncClient
    world: CanarySearchWorld
    service: MockAppService
    key_name: str = "hr.user"

    async def session(self) -> str:
        """Start a session over the key's whole scope and return its ID."""
        created = await self.client.post(
            "/v1/chat/sessions", json={}, headers=bearer(self.world.keys[self.key_name])
        )
        assert created.status_code == 201, created.text
        return str(created.json()["session_id"])

    async def ask(
        self, message: str = QUESTION, *, idempotency_key: str | None = None, **body: object
    ) -> Response:
        """Ask one question, in instant mode unless ``body`` names another."""
        headers = bearer(self.world.keys[self.key_name])
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        return await self.client.post(
            "/v1/chat/completions",
            json={"message": message, "mode": "instant", **body},
            headers=headers,
        )

    async def messages(self, session_id: str) -> Response:
        """Read the session's messages, newest first."""
        return await self.client.get(
            f"/v1/chat/sessions/{session_id}/messages",
            headers=bearer(self.world.keys[self.key_name]),
        )


@pytest_asyncio.fixture
async def chat() -> AsyncIterator[_Chat]:
    """Yield hr.user's chat over a canary world of the test's own."""
    service = MockAppService()
    service.chat.answer = ANSWER
    async with (
        canary_search_world() as world,
        canary_client(world, service, admin=canary_admin(world)) as client,
    ):
        yield _Chat(client, world, service)


async def _answered(chat: _Chat, session_id: str) -> dict[str, Any]:
    """Ask ``QUESTION`` in the session and return the completion."""
    response = await chat.ask(session_id=session_id)
    assert response.status_code == 200, response.text
    completion: dict[str, Any] = response.json()
    return completion


def _take_away_employees(world: CanarySearchWorld, change: str) -> None:
    """Take the EMPLOYEES canary document from hr.user, whose grants stay as they are.

    ``purged`` removes its row. ``retired`` leaves it no ACTIVE version, as a document deleted
    at its source is. ``moved`` labels it with the TECH source, which hr.user may not read.
    """
    employees = world.store.document("employees", CANARY_DOCUMENT_NAME)
    if change == "purged":
        world.store.remove_document(employees.document_id)
    elif change == "retired":
        world.store.put_document(replace(employees, active_version_id=None))
    else:
        tech = world.store.document("tech", CANARY_DOCUMENT_NAME)
        world.store.put_document(replace(employees, labels=tech.labels))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["purged", "retired", "moved"])
async def test_messages_redact_an_answer_that_cites_a_document_taken_away(
    chat: _Chat, change: str
) -> None:
    """An answer reads back empty once one document it cites is gone, and its question stays.

    Mutants killed: only the fingerprint compared, which never changes here; an unknown
    document counted as readable; the ACTIVE version not checked; the labels not checked.
    """
    session_id = await chat.session()
    completion = await _answered(chat, session_id)
    before = await chat.messages(session_id)

    _take_away_employees(chat.world, change)
    response = await chat.messages(session_id)

    assert EMPLOYEES_CANARY in before.text
    assert response.status_code == 200, response.text
    answer, question = response.json()["items"]
    assert (answer["message_id"], answer["content"], answer["citations"]) == (
        completion["completion_id"],
        "",
        [],
    )
    assert answer["redacted"] is True
    assert (question["content"], question["redacted"]) == (QUESTION, False)
    assert EMPLOYEES_CANARY not in response.text


@pytest.mark.asyncio
async def test_messages_redact_for_a_tenant_wide_reader_too(chat: _Chat) -> None:
    """A purge hides an answer from a key that reads the whole tenant, whose scope never shrinks.

    Mutant killed: the lookup skipped for a whole-tenant scope, which every document of the
    tenant is in, so a deleted project's text stays in the history of its widest readers.
    """
    chat.key_name = "acl.admin"
    session_id = await chat.session()
    completion = await _answered(chat, session_id)

    chat.world.store.remove_document(DocumentId(completion["citations"][0]["document_id"]))
    response = await chat.messages(session_id)

    assert response.status_code == 200, response.text
    answer = response.json()["items"][0]
    assert (answer["content"], answer["citations"], answer["redacted"]) == ("", [], True)


@pytest.mark.asyncio
async def test_messages_show_the_answer_again_once_its_documents_are_readable(
    chat: _Chat,
) -> None:
    """A newer ACTIVE version makes a retired document readable, and its answer whole again.

    Mutants killed: the ACTIVE version compared with the one the answer was made from, which
    hides every answer about a document that is updated; the redaction written to the store.
    """
    session_id = await chat.session()
    completion = await _answered(chat, session_id)
    employees = chat.world.store.document("employees", CANARY_DOCUMENT_NAME)

    _take_away_employees(chat.world, "retired")
    retired = await chat.messages(session_id)
    chat.world.store.put_document(
        replace(employees, active_version_id=DocumentVersionId("docver-newer"))
    )
    response = await chat.messages(session_id)

    assert retired.json()["items"][0]["redacted"] is True
    answer = response.json()["items"][0]
    assert (answer["content"], answer["citations"], answer["redacted"]) == (
        completion["answer"],
        completion["citations"],
        False,
    )


@pytest.mark.asyncio
async def test_messages_look_up_a_pages_cited_documents_once(chat: _Chat) -> None:
    """A page costs one document lookup however many answers cite, and none when none does.

    Mutant killed: one lookup per answer, up to fifty for one page.
    """
    citing, uncited = await chat.session(), await chat.session()
    await _answered(chat, citing)
    await _answered(chat, citing)
    chat.service.chat.answer = UNCITED_ANSWER
    await _answered(chat, uncited)
    lookups = chat.world.store.calls

    before = lookups["document_facts"]
    page = await chat.messages(citing)
    after_citing = lookups["document_facts"]
    await chat.messages(uncited)

    assert [item["redacted"] for item in page.json()["items"]] == [False] * 4
    assert after_citing - before == 1
    assert lookups["document_facts"] == after_citing


@pytest.mark.asyncio
async def test_permission_store_down_shows_and_replays_no_cited_answer(chat: _Chat) -> None:
    """An unreadable permission store answers 503 with no text, for the history and a replay.

    Mutants killed: an outage taken for "still readable", which shows the text; or for
    "taken away", which tells the client to give up on a key that works again later.
    """
    session_id = await chat.session()
    first = await chat.ask(session_id=session_id, idempotency_key=IDEMPOTENCY_KEY)
    assert first.status_code == 200, first.text

    chat.world.store.fail = True
    history = await chat.messages(session_id)
    replay = await chat.ask(session_id=session_id, idempotency_key=IDEMPOTENCY_KEY)

    for response in (history, replay):
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "dependency_unavailable"
        assert EMPLOYEES_CANARY not in response.text


@pytest.mark.asyncio
async def test_new_turn_sends_no_answer_that_cites_a_document_taken_away(chat: _Chat) -> None:
    """Neither model call of a later turn gets the answer, and the answer call gets no question.

    Mutants killed: the prompt or the scope check reading the history with the fingerprint
    check only, which sends the removed text to the model.
    """
    session_id = await chat.session()
    await _answered(chat, session_id)

    _take_away_employees(chat.world, "purged")
    response = await chat.ask(FOLLOW_UP, session_id=session_id, mode="classic")

    assert response.status_code == 200, response.text
    scope_check, answer = (
        "\n".join(str(message.content) for message in requests[-1].messages)
        for requests in (chat.service.chat.gate_requests, chat.service.chat.requests)
    )
    for prompt in (scope_check, answer):
        assert EMPLOYEES_CANARY not in prompt
        assert FOLLOW_UP in prompt
    assert QUESTION in scope_check
    assert QUESTION not in answer


@pytest.mark.asyncio
async def test_replay_is_refused_once_a_cited_document_is_taken_away(chat: _Chat) -> None:
    """The same ``Idempotency-Key`` answers 422 instead of a stored answer that cites it.

    Mutant killed: the stored completion returned unchecked, which hands out the removed text
    for the rest of the key's 24 hours.
    """
    first = await chat.ask(idempotency_key=IDEMPOTENCY_KEY)
    replayed = await chat.ask(idempotency_key=IDEMPOTENCY_KEY)
    calls = len(chat.service.chat.requests)

    _take_away_employees(chat.world, "purged")
    response = await chat.ask(idempotency_key=IDEMPOTENCY_KEY)

    assert replayed.content == first.content
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert (error["code"], error["details"][0]["field"]) == ("validation_error", "Idempotency-Key")
    assert EMPLOYEES_CANARY not in response.text
    assert len(chat.service.chat.requests) == calls


@pytest.mark.asyncio
async def test_a_streamed_replay_is_refused_once_a_cited_document_is_taken_away(
    chat: _Chat,
) -> None:
    """A streamed retry gets the stored answer only while its cited documents are readable.

    Mutant killed: the stored completion checked on the JSON path only, so the same key with
    ``stream`` set hands out the removed text.
    """
    first = await chat.ask(idempotency_key=IDEMPOTENCY_KEY, stream=True)
    calls = len(chat.service.chat.requests)
    replayed = await chat.ask(idempotency_key=IDEMPOTENCY_KEY, stream=True)

    _take_away_employees(chat.world, "purged")
    response = await chat.ask(idempotency_key=IDEMPOTENCY_KEY, stream=True)

    for stream in (first, replayed):
        assert "event: run.completed" in stream.text
        assert EMPLOYEES_CANARY in stream.text
    assert replayed.headers["idempotency-replayed"] == "true"
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"][0]["field"] == "Idempotency-Key"
    assert EMPLOYEES_CANARY not in response.text
    assert len(chat.service.chat.requests) == calls
