"""Story 5 AC1-AC4: chat sessions and history on the explorer contract."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

import pytest
from app_test_access import AccessFixture
from app_test_conversations import (
    ALICE,
    BOB,
    CONVERSATIONS,
    DEFAULT_READER_FINGERPRINT,
    auth,
    chat_app,
    identity,
    message,
)
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_runtime.memory.messages import CitationRecord, ExchangeRecord, record_exchange

pytestmark = pytest.mark.blackbox

SESSION_FIELDS = {
    "session_id",
    "title",
    "project_id",
    "profile_id",
    "message_count",
    "created_at",
    "updated_at",
}
MESSAGE_FIELDS = {
    "message_id",
    "session_id",
    "role",
    "content",
    "mode",
    "citations",
    "trace_id",
    "feedback",
    "created_at",
    "redacted",
}
CITATION = CitationRecord(
    n=1,
    chunk_id="chk_9f31",
    document_id="doc_2",
    title="DEMO-2 · Rollback runbook",
    snippet="Roll back to the previous release tag.",
    url="https://example.test/browse/DEMO-2",
    page=None,
)


@pytest.fixture
def service() -> MockAppService:
    """A mock app service with a demo project in DEFAULT and a globex-hr project in GLOBEX."""
    double = MockAppService()
    double.tenant_projects = {"DEFAULT": {"demo"}, "GLOBEX": {"globex-hr"}}
    double.catalog.add(
        "demo",
        "demo/demo-tickets",
        ("scope-demo-tickets",),
        source_id="src_demo_tickets",
        documents=1,
    )
    return double


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, service: MockAppService) -> Iterator[TestClient]:
    """A test client of the chat app over the mock service."""
    with TestClient(chat_app(monkeypatch, service)) as test_client:
        yield test_client


def _create(
    client: TestClient, access: AccessFixture, body: dict[str, object], caller: str = ALICE
) -> str:
    response = client.post(CONVERSATIONS, json=body, headers=auth(access, caller))
    assert response.status_code == 201, response.text
    return str(response.json()["session_id"])


async def _two_turns(
    access: AccessFixture, service: MockAppService, session_id: str
) -> tuple[str, str]:
    owner = identity(access, session_id)
    first = await record_exchange(
        service.conversations,
        owner,
        ExchangeRecord(
            question="Which runbook covers rollback?",
            answer="DEMO-2 [1].",
            mode="classic",
            trace_id="0af7651916cd43dd8448eb211c80319c",
            citations=(CITATION,),
            access_fingerprint=DEFAULT_READER_FINGERPRINT,
        ),
    )
    second = await record_exchange(
        service.conversations,
        owner,
        ExchangeRecord(
            question="And the billing service?",
            answer="One runbook matches: DEMO-2 [1].",
            mode="instant",
            trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
            citations=(CITATION,),
            access_fingerprint=DEFAULT_READER_FINGERPRINT,
        ),
    )
    return first[1].message_id, second[1].message_id


def test_an_empty_body_creates_an_unscoped_session(
    client: TestClient, access: AccessFixture
) -> None:
    """An empty body creates an unscoped, untitled, empty session that is not cacheable."""
    response = client.post(CONVERSATIONS, json={}, headers=auth(access))

    assert response.status_code == 201
    session = response.json()
    assert set(session) == SESSION_FIELDS
    assert session["session_id"].startswith("ses_")
    assert session["project_id"] is None
    assert session["profile_id"] is None
    assert session["title"] == ""
    assert session["message_count"] == 0
    assert response.headers["cache-control"] == "no-store"


def test_a_titled_project_session_answers_the_explorer_session(
    client: TestClient, access: AccessFixture
) -> None:
    """A session created with a title and a project returns the full session shape with both set."""
    response = client.post(
        CONVERSATIONS,
        json={"title": "Rollback runbooks", "project_id": "demo"},
        headers=auth(access),
    )

    assert response.status_code == 201
    session = response.json()
    assert set(session) == SESSION_FIELDS
    assert session["session_id"].startswith("ses_")
    assert session["title"] == "Rollback runbooks"
    assert session["project_id"] == "demo"
    assert session["profile_id"] is None
    assert session["message_count"] == 0
    created = datetime.fromisoformat(session["created_at"])
    assert created.utcoffset() is not None
    assert session["updated_at"] == session["created_at"]


@pytest.mark.parametrize("project_id", ["nope", "globex-hr"], ids=["unknown", "other-tenant"])
def test_a_project_outside_the_callers_tenant_is_not_found(
    client: TestClient, project_id: str, access: AccessFixture
) -> None:
    """The project store refuses a project outside the caller's tenant with 404, no session made.

    This double's retrieval skips the grants narrowing, so the 404 comes from the project
    store; the canary session tests cover the narrowing itself.
    """
    response = client.post(
        CONVERSATIONS,
        json={"project_id": project_id},
        headers=auth(access),
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert response.json()["error"]["message"] == "Project was not found"
    assert response.json()["error"]["details"] is None
    assert client.get(CONVERSATIONS, headers=auth(access)).json()["items"] == []


def test_a_profile_is_refused_until_v2_1(client: TestClient, access: AccessFixture) -> None:
    """A profile_id is refused with 422 on profile_id, since profiles are not supported yet."""
    response = client.post(CONVERSATIONS, json={"profile_id": "hr-assistant"}, headers=auth(access))

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert [detail["field"] for detail in error["details"]] == ["profile_id"]


@pytest.mark.parametrize("retired", [{"tenant_id": "DEFAULT"}, {"greeting": "Hi"}])
def test_retired_session_fields_are_refused(
    client: TestClient, retired: dict[str, object], access: AccessFixture
) -> None:
    """Session fields from the retired contract are refused with 422 validation_error."""
    response = client.post(CONVERSATIONS, json=retired, headers=auth(access))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_history_after_two_turns_is_newest_first_with_citations(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """After two turns the history is four messages, newest first, with citations."""
    session_id = _create(client, access, {"title": "Rollback runbooks", "project_id": "demo"})
    _, newest_answer = await _two_turns(access, service, session_id)

    response = client.get(f"{CONVERSATIONS}/{session_id}/messages", headers=auth(access))

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    page = response.json()
    assert page["next_cursor"] is None
    items = page["items"]
    assert [item["role"] for item in items] == ["assistant", "user", "assistant", "user"]
    assert all(set(item) == MESSAGE_FIELDS for item in items)
    newest = items[0]
    assert newest["message_id"] == newest_answer
    assert newest["message_id"].startswith("msg_")
    assert newest["session_id"] == session_id
    assert newest["content"] == "One runbook matches: DEMO-2 [1]."
    assert newest["mode"] == "instant"
    assert newest["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert newest["feedback"] is None
    assert newest["redacted"] is False
    assert newest["citations"] == [
        {
            "n": 1,
            "chunk_id": "chk_9f31",
            "document_id": "doc_2",
            "title": "DEMO-2 · Rollback runbook",
            "snippet": "Roll back to the previous release tag.",
            "url": "https://example.test/browse/DEMO-2",
            "page": None,
            "document_version_id": None,
            "document_kind": None,
            "section_path": [],
            "source_item_id": None,
        }
    ]
    assert items[2]["mode"] == "classic"
    for user in (items[1], items[3]):
        assert user["mode"] is None
        assert user["citations"] == []
        assert user["trace_id"] is None
    listed = client.get(CONVERSATIONS, headers=auth(access)).json()["items"]
    assert listed[0]["session_id"] == session_id
    assert listed[0]["message_count"] == 4


@pytest.mark.asyncio
async def test_history_pages_walk_every_message_once_newest_first(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """Paging a four-message history by three returns three then one, newest first."""
    session_id = _create(client, access, {})
    await _two_turns(access, service, session_id)
    path = f"{CONVERSATIONS}/{session_id}/messages"

    first = client.get(path, params={"limit": 3}, headers=auth(access)).json()
    second = client.get(
        path, params={"limit": 3, "cursor": first["next_cursor"]}, headers=auth(access)
    ).json()
    whole = client.get(path, headers=auth(access)).json()

    assert len(first["items"]) == 3
    assert first["next_cursor"]
    assert len(second["items"]) == 1
    assert second["next_cursor"] is None
    assert [item["message_id"] for item in first["items"] + second["items"]] == [
        item["message_id"] for item in whole["items"]
    ]


@pytest.mark.parametrize("limit", [0, 101])
def test_the_history_page_limit_is_bounded(
    client: TestClient, limit: int, access: AccessFixture
) -> None:
    """A history page limit outside the allowed range answers 422."""
    session_id = _create(client, access, {})

    response = client.get(
        f"{CONVERSATIONS}/{session_id}/messages", params={"limit": limit}, headers=auth(access)
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_a_stored_session_from_before_access_control_reads_back_redacted(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A session stored before access control stays listed, and its question reads back.

    Its answer, stored with no scope fingerprint and citations in the pre-contract shape,
    reads back redacted: no text, no citations and ``redacted`` true.
    """
    legacy = identity(access, "session-0b9c1f2e3d4a5b6c7d8e9f0a1b2c3d4e")
    await service.conversations.create(legacy)
    await service.conversations.append_messages(
        legacy,
        (
            message("msg-1", "user", "Where is the runbook?"),
            message(
                "msg-2",
                "assistant",
                'See [Source 1: "Runbook" — Setup].',
                citations_json=(
                    '[{"document_id": "doc-1", "chunk_id": "chunk-1", "score": 0.9,'
                    ' "document_title": "Runbook", "section_path": ["Setup"]}]'
                ),
            ),
        ),
    )

    response = client.get(f"{CONVERSATIONS}/{legacy.session_id}/messages", headers=auth(access))

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["message_id"] for item in items] == ["msg-2", "msg-1"]
    assert items[0]["session_id"] == "session-0b9c1f2e3d4a5b6c7d8e9f0a1b2c3d4e"
    assert items[0]["mode"] is None
    assert items[0]["trace_id"] is None
    assert (items[0]["content"], items[0]["citations"], items[0]["redacted"]) == ("", [], True)
    assert (items[1]["content"], items[1]["redacted"]) == ("Where is the runbook?", False)
    assert "doc-1" not in response.text
    assert "Setup" not in response.text
    listed = client.get(CONVERSATIONS, headers=auth(access)).json()["items"]
    assert [row["session_id"] for row in listed] == [legacy.session_id]
    assert listed[0]["title"] == ""
    assert listed[0]["project_id"] is None


def test_another_readers_session_is_not_found(client: TestClient, access: AccessFixture) -> None:
    """Another reader's session history answers 404 not_found."""
    session_id = _create(client, access, {"title": "Alice only"})

    response = client.get(f"{CONVERSATIONS}/{session_id}/messages", headers=auth(access, BOB))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_an_unknown_session_is_not_found(client: TestClient, access: AccessFixture) -> None:
    """An unknown session ID answers 404 not_found."""
    response = client.get(f"{CONVERSATIONS}/ses_nope/messages", headers=auth(access))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_the_list_answers_items_of_sessions_with_a_null_last_cursor(
    client: TestClient, access: AccessFixture
) -> None:
    """The list answers items and a null next_cursor, each item in the session shape."""
    session_id = _create(client, access, {"title": "Rollback runbooks", "project_id": "demo"})

    response = client.get(CONVERSATIONS, headers=auth(access))

    assert response.status_code == 200
    page = response.json()
    assert set(page) == {"items", "next_cursor"}
    assert page["next_cursor"] is None
    assert [set(item) for item in page["items"]] == [SESSION_FIELDS]
    assert page["items"][0]["session_id"] == session_id
    assert page["items"][0]["project_id"] == "demo"


def test_the_list_is_newest_first_and_only_the_callers_own(
    client: TestClient, access: AccessFixture
) -> None:
    """The list shows the caller's sessions newest first and none of another user's."""
    older = _create(client, access, {"title": "First"})
    newer = _create(client, access, {"title": "Second"})
    _create(client, access, {"title": "Bob's"}, BOB)

    items = client.get(CONVERSATIONS, headers=auth(access)).json()["items"]

    assert [item["session_id"] for item in items] == [newer, older]


def test_the_list_searches_titles(client: TestClient, access: AccessFixture) -> None:
    """The q filter matches titles case-insensitively and treats % and _ literally."""
    rollback = _create(client, access, {"title": "Rollback runbooks"})
    _create(client, access, {"title": "Deploy checklist"})
    _create(client, access, {"title": "100%_literal"})

    matched = client.get(CONVERSATIONS, params={"q": "rollback"}, headers=auth(access)).json()
    literal = client.get(CONVERSATIONS, params={"q": "0%_"}, headers=auth(access)).json()
    wildcard = client.get(CONVERSATIONS, params={"q": "%"}, headers=auth(access)).json()

    assert [item["session_id"] for item in matched["items"]] == [rollback]
    assert [item["title"] for item in literal["items"]] == ["100%_literal"]
    assert [item["title"] for item in wildcard["items"]] == ["100%_literal"]


def test_the_list_pages_with_a_cursor(client: TestClient, access: AccessFixture) -> None:
    """Following next_cursor lists three sessions across two pages, newest first."""
    created = [_create(client, access, {"title": f"Session {index}"}) for index in range(3)]

    first = client.get(CONVERSATIONS, params={"limit": 2}, headers=auth(access)).json()
    second = client.get(
        CONVERSATIONS, params={"limit": 2, "cursor": first["next_cursor"]}, headers=auth(access)
    ).json()

    assert first["next_cursor"]
    assert second["next_cursor"] is None
    listed = [item["session_id"] for item in first["items"] + second["items"]]
    assert listed == list(reversed(created))


def test_a_session_from_the_new_route_still_answers_completions(
    client: TestClient, access: AccessFixture
) -> None:
    """A session created through the conversations route can be used for a chat completion."""
    session_id = _create(client, access, {"project_id": "demo"})

    response = client.post(
        "/v1/chat/completions",
        json={"session_id": session_id, "message": "Which runbook covers rollback?"},
        headers=auth(access),
    )

    assert response.status_code == 200
    assert response.json()["session_id"] == session_id


def test_another_reader_cannot_complete_in_a_session_or_replay_its_answer(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """Kills replay claims shared across users: BOB would get ALICE's stored answer."""
    session_id = _create(client, access, {"project_id": "demo"}, ALICE)
    body = {"session_id": session_id, "message": "Which runbook covers rollback?"}
    key = {"Idempotency-Key": "session-key-1"}
    first = client.post("/v1/chat/completions", json=body, headers={**auth(access, ALICE), **key})

    foreign = client.post("/v1/chat/completions", json=body, headers={**auth(access, BOB), **key})

    assert first.status_code == 200
    assert foreign.status_code == 404
    assert foreign.json()["error"]["code"] == "not_found"
    assert len(service.chat.requests) == 1
