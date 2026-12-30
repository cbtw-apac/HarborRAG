"""Story 5 AC5-AC12: ``POST /v1/chat/completions`` as JSON on the explorer contract.

Every request runs the production chat pipeline over a fake model and fake retrieval
(``MockAppService``), so these tests see what the pipeline sends to the model and to
retrieval as well as what it answers and stores.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from app_test_access import AccessFixture
from app_test_conversations import auth, chat_app
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_core.models.errors import HarborChatConnectionError
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.testing.chat_service_double import ANSWER

pytestmark = pytest.mark.blackbox

COMPLETIONS = "/v1/chat/completions"
COMPLETION_FIELDS = {
    "completion_id",
    "session_id",
    "trace_id",
    "mode",
    "answer",
    "citations",
    "usage",
}
CITATION_FIELDS = {
    "n",
    "chunk_id",
    "document_id",
    "title",
    "snippet",
    "url",
    "page",
    "document_version_id",
    "document_kind",
    "section_path",
    "source_item_id",
}
USAGE_FIELDS = {
    "mode",
    "reasoning",
    "steps",
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "cost_usd",
    "citations_dropped",
}
QUESTION = "Which runbook covers rolling back the billing service?"
KEY = "5f0c2b1e-8d4a-4c3e-9f7b-1a2b3c4d5e6f"
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
MARKER = re.compile(r"\[(\d+)\]")


@pytest.fixture
def service() -> MockAppService:
    """The app service double with three projects of DEFAULT, one of them empty."""
    double = MockAppService()
    double.tenant_projects = {"DEFAULT": {"demo", "empty", "other"}}
    double.catalog.add(
        "demo",
        "demo/demo-tickets",
        ("scope-demo-tickets",),
        source_id="src_demo_tickets",
        documents=4,
    )
    double.catalog.add(
        "demo", "demo/demo-wiki", ("scope-demo-wiki",), source_id="src_demo_wiki", documents=3
    )
    double.catalog.add("other", "other/conn", ("scope-other",), source_id="src_conn", documents=2)
    double.catalog.add("empty", "empty/new-board", (), source_id="src_new_board", documents=0)
    return double


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, service: MockAppService) -> Iterator[TestClient]:
    """A client of the chat app over ``service``, with its lifespan running."""
    with TestClient(chat_app(monkeypatch, service)) as test_client:
        yield test_client


def _session(client: TestClient, access: AccessFixture, project_id: str | None = "demo") -> str:
    body = {} if project_id is None else {"project_id": project_id}
    response = client.post("/v1/chat/sessions", json=body, headers=auth(access))
    assert response.status_code == 201, response.text
    return str(response.json()["session_id"])


def _ask(
    client: TestClient, access: AccessFixture, body: dict[str, object], **headers: str
) -> tuple[int, dict[str, object]]:
    response = client.post(COMPLETIONS, json=body, headers={**auth(access), **headers})
    return response.status_code, response.json()


def _history(client: TestClient, access: AccessFixture, session_id: str) -> list[dict[str, object]]:
    response = client.get(f"/v1/chat/sessions/{session_id}/messages", headers=auth(access))
    assert response.status_code == 200, response.text
    return list(response.json()["items"])


def _field(body: dict[str, object]) -> str:
    error = body["error"]
    assert isinstance(error, dict)
    details = error["details"]
    if isinstance(details, list):
        return str(details[0]["field"])
    assert isinstance(details, dict)
    return str(details["field"])


def _code(body: dict[str, object]) -> str:
    error = body["error"]
    assert isinstance(error, dict)
    return str(error["code"])


def test_a_classic_answer_has_exactly_the_explorer_fields(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A classic answer carries exactly the explorer's completion, citation and usage fields."""
    session_id = _session(client, access)

    status, body = _ask(
        client,
        access,
        {"session_id": session_id, "message": QUESTION, "mode": "classic", "stream": False},
        **{"X-Trace-Id": TRACE},
    )

    assert status == 200, body
    assert set(body) == COMPLETION_FIELDS
    assert body["session_id"] == session_id
    assert body["mode"] == "classic"
    assert body["trace_id"] == TRACE
    assert str(body["completion_id"]).startswith("msg_")
    citations = body["citations"]
    assert isinstance(citations, list) and citations
    assert all(set(citation) == CITATION_FIELDS for citation in citations)
    usage = body["usage"]
    assert isinstance(usage, dict)
    assert set(usage) == USAGE_FIELDS
    assert usage["mode"] == "classic"
    assert usage["reasoning"] == "off"
    assert usage["steps"] == 1
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (4, 2)
    assert usage["reasoning_tokens"] == 0
    assert usage["cost_usd"] is None


def test_usage_adds_up_every_model_call_of_the_turn(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """Usage sums the tokens and cost of every model call the turn made."""
    session_id = _session(client, access)
    service.chat.cost = 0.001

    _, classic = _ask(client, access, {"session_id": session_id, "message": QUESTION})
    _, instant = _ask(
        client, access, {"session_id": session_id, "message": QUESTION, "mode": "instant"}
    )

    assert classic["usage"]["prompt_tokens"] == 4  # type: ignore[index]
    assert classic["usage"]["cost_usd"] == pytest.approx(0.002)  # type: ignore[index]
    assert instant["usage"]["prompt_tokens"] == 2  # type: ignore[index]
    assert instant["usage"]["cost_usd"] == pytest.approx(0.001)  # type: ignore[index]


def test_every_citation_has_a_marker_and_an_invented_number_is_dropped(
    client: TestClient,
    access: AccessFixture,
) -> None:
    """Each citation has a marker in the answer; a marker with no citation stays as written."""
    session_id = _session(client, access)

    _, body = _ask(client, access, {"session_id": session_id, "message": QUESTION})

    answer = str(body["answer"])
    citations = body["citations"]
    assert isinstance(citations, list)
    markers = {int(number) for number in MARKER.findall(answer)}
    assert {citation["n"] for citation in citations} == {1, 2}
    assert markers == {1, 2}
    assert (
        answer
        == "Two runbooks match: DEMO-2 [1] and DEMO-1 [2]; see also . DEMO-2 [1] covers rollback."
    )
    assert body["usage"]["citations_dropped"] == 1
    first, second = citations
    assert (first["n"], first["chunk_id"], first["document_id"]) == (1, "chk_2", "doc_2")
    assert first["title"] == "DEMO-2 Rollback runbook"
    assert first["page"] == 2 and first["url"] is None
    assert len(first["snippet"]) <= 300
    assert (second["n"], second["chunk_id"]) == (2, "chk_1")
    assert second["url"] == "https://jira.example.test/browse/DEMO-1" and second["page"] is None
    assert (
        second["snippet"]
        == "The deploy runbook lists the steps that promote a release to production."
    )


def test_retrieval_reads_only_the_session_projects_connections(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """Retrieval is filtered to the connections of the session's project."""
    session_id = _session(client, access)

    _ask(client, access, {"session_id": session_id, "message": QUESTION})

    request = service.retrieval.request
    assert request is not None
    assert request.filters == {"source_scope_id": ["scope-demo-tickets", "scope-demo-wiki"]}


def test_the_model_calls_carry_the_completions_trace_id(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """Both model calls of a turn carry the completion's trace ID."""
    session_id = _session(client, access)

    _, body = _ask(
        client, access, {"session_id": session_id, "message": QUESTION}, **{"X-Trace-Id": TRACE}
    )

    assert body["trace_id"] == TRACE
    assert service.chat.requests[0].metadata.trace_id == TRACE
    assert service.chat.gate_requests[0].metadata.trace_id == TRACE


def test_instant_skips_the_scope_check_call_and_neither_mode_observes_the_graph(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """Instant mode skips the scope-check call; both modes search flat, whatever the setting."""
    service.use_chat_settings(RuntimeSettings(chat_retrieval_graph_search=True))
    session_id = _session(client, access)

    classic_status, classic = _ask(client, access, {"session_id": session_id, "message": QUESTION})
    classic_retrieval = service.retrieval.request
    instant_status, instant = _ask(
        client, access, {"session_id": session_id, "message": QUESTION, "mode": "instant"}
    )
    instant_retrieval = service.retrieval.request

    assert (classic_status, instant_status) == (200, 200)
    assert classic["mode"] == "classic" and instant["mode"] == "instant"
    assert instant["usage"]["mode"] == "instant"  # type: ignore[index]
    assert len(service.chat.gate_requests) == 1
    assert len(service.chat.requests) == 2
    assert classic_retrieval.observe_graph is False  # type: ignore[union-attr]
    assert instant_retrieval.observe_graph is False  # type: ignore[union-attr]
    assert instant_retrieval.top_k == classic_retrieval.top_k  # type: ignore[union-attr]
    assert instant_retrieval.filters == classic_retrieval.filters  # type: ignore[union-attr]


def test_a_one_off_question_answers_without_creating_a_session(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A question with no session answers without storing one, over the named project."""
    status, body = _ask(client, access, {"message": QUESTION, "project_ids": ["demo"]})

    assert status == 200, body
    assert body["session_id"] is None
    assert set(body) == COMPLETION_FIELDS
    assert client.get("/v1/chat/sessions", headers=auth(access)).json()["items"] == []
    request = service.retrieval.request
    assert request is not None
    assert request.filters == {"source_scope_id": ["scope-demo-tickets", "scope-demo-wiki"]}


def test_project_ids_inside_a_session_are_refused(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A session's question may not name ``project_ids``; the session fixes the project."""
    session_id = _session(client, access)

    status, body = _ask(
        client, access, {"session_id": session_id, "message": QUESTION, "project_ids": ["other"]}
    )

    assert status == 422
    assert _code(body) == "validation_error"
    assert _field(body) == "project_ids"
    assert not service.chat.requests and not service.chat.gate_requests


def test_a_connection_outside_the_sessions_project_is_out_of_scope(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A connection of another project is ``connection_out_of_scope``, before any call."""
    session_id = _session(client, access)

    status, body = _ask(
        client,
        access,
        {"session_id": session_id, "message": QUESTION, "connections": ["other/conn"]},
    )

    assert status == 422
    assert _code(body) == "connection_out_of_scope"
    assert not service.chat.requests and not service.chat.gate_requests


def test_a_connection_inside_the_scope_narrows_retrieval_to_it(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A connection of the session's project narrows retrieval to that connection."""
    session_id = _session(client, access)

    status, _ = _ask(
        client,
        access,
        {"session_id": session_id, "message": QUESTION, "connections": ["demo/demo-wiki"]},
    )

    assert status == 200
    assert service.retrieval.request.filters == {"source_scope_id": ["scope-demo-wiki"]}  # type: ignore[union-attr]


def test_a_filter_narrows_retrieval_and_an_unsupported_one_is_refused(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """An ``and`` filter narrows retrieval; an ``or`` filter fails on ``filters``."""
    session_id = _session(client, access)
    supported = {
        "and": [
            {"field": "connection", "op": "in", "value": ["demo/demo-tickets"]},
            {"field": "document_kind", "op": "eq", "value": "jira_issue"},
        ]
    }

    ok_status, _ = _ask(
        client, access, {"session_id": session_id, "message": QUESTION, "filters": supported}
    )
    or_status, or_body = _ask(
        client,
        access,
        {
            "session_id": session_id,
            "message": QUESTION,
            "filters": {"or": [{"field": "document_kind", "op": "eq", "value": "page"}]},
        },
    )

    assert ok_status == 200
    assert service.retrieval.request.filters == {  # type: ignore[union-attr]
        "document_kind": "jira_issue",
        "source_scope_id": ["scope-demo-tickets"],
    }
    assert or_status == 422
    assert _field(or_body) == "filters"


@pytest.mark.parametrize(
    "condition",
    [
        {"field": "source_scope_id", "op": "eq", "value": 5},
        {"field": "source_scope_id", "op": "in", "value": [5]},
        {"field": "document_kind", "op": "gte", "value": 3},
        {"field": "document_kind", "op": "contains", "value": "jira"},
        {"field": "no_such_key", "op": "eq", "value": "x"},
        {"field": "page_id", "op": "eq", "value": 123456},
        {"field": "fields.years", "op": "eq", "value": 2**63},
        {"field": "fields.years", "op": "gte", "value": 10**400},
    ],
    ids=[
        "numeric-scope",
        "numeric-scope-list",
        "range-on-keyword",
        "contains",
        "unindexed",
        "number-on-keyword",
        "eq-beyond-64-bits",
        "range-beyond-64-bits",
    ],
)
def test_a_filter_retrieval_cannot_apply_is_refused_on_filters(
    client: TestClient, service: MockAppService, condition: dict[str, object], access: AccessFixture
) -> None:
    """A condition retrieval cannot apply fails on ``filters`` before retrieval runs."""
    session_id = _session(client, access)

    status, body = _ask(
        client,
        access,
        {"session_id": session_id, "message": QUESTION, "filters": {"and": [condition]}},
    )

    assert status == 422, body
    assert _code(body) == "validation_error"
    assert _field(body) == "filters"
    assert service.retrieval.request is None


@pytest.mark.parametrize("years", [5, 2.5])
def test_a_number_field_takes_one_number(
    client: TestClient, service: MockAppService, years: float, access: AccessFixture
) -> None:
    """A whole number and a decimal both reach retrieval as the value to equal."""
    session_id = _session(client, access)
    condition = {"field": "fields.years", "op": "eq", "value": years}

    status, body = _ask(
        client,
        access,
        {"session_id": session_id, "message": QUESTION, "filters": {"and": [condition]}},
    )

    assert status == 200, body
    assert service.retrieval.request.filters["fields.years"] == years  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("body", "code", "field"),
    [
        ({"message": ""}, "validation_error", "message"),
        ({"message": "x" * 8001}, "validation_error", "message"),
        ({"message": "  \n\t "}, "validation_error", "message"),
        ({"message": QUESTION, "mode": "advanced"}, "mode_unavailable", "mode"),
        ({"message": QUESTION, "mode": "auto"}, "mode_unavailable", "mode"),
        ({"message": QUESTION, "mode": "bogus"}, "validation_error", "mode"),
        ({"message": QUESTION, "reasoning": "high"}, "validation_error", "reasoning"),
        ({"message": QUESTION, "reasoning": "low"}, "validation_error", "reasoning"),
    ],
    ids=[
        "empty",
        "too-long",
        "blank",
        "advanced",
        "auto",
        "bogus-mode",
        "reasoning-high",
        "reasoning-low",
    ],
)
def test_invalid_completion_input_is_refused_before_any_model_call(  # noqa: PLR0913 - fixtures plus the case
    client: TestClient,
    service: MockAppService,
    body: dict[str, object],
    code: str,
    field: str,
    access: AccessFixture,
) -> None:
    """Bad completion input fails on its field with its code, before any model call."""
    session_id = _session(client, access)

    status, error = _ask(client, access, {"session_id": session_id, **body})

    assert status == 422
    assert _code(error) == code
    assert _field(error) == field
    assert not service.chat.requests and not service.chat.gate_requests


def test_eight_thousand_characters_are_accepted(client: TestClient, access: AccessFixture) -> None:
    """A message of exactly 8,000 characters is accepted."""
    session_id = _session(client, access)

    status, _ = _ask(client, access, {"session_id": session_id, "message": "x" * 8000})

    assert status == 200


@pytest.mark.parametrize(
    "retired",
    [
        {"prompt": QUESTION},
        {"idempotency_key": KEY},
        {"tenant_id": "DEFAULT"},
        {"model": "primary"},
        {"graph_search": True},
        {"project_id": "demo"},
    ],
    ids=["prompt", "idempotency_key", "tenant_id", "model", "graph_search", "project_id"],
)
def test_retired_request_fields_are_refused_without_an_alias(
    client: TestClient, retired: dict[str, object], access: AccessFixture
) -> None:
    """A retired request field is refused as an unknown field, named only by ``body``.

    Kills an alias that still accepts a retired field, and a 422 that repeats its name.
    """
    session_id = _session(client, access)

    status, body = _ask(client, access, {"session_id": session_id, "message": QUESTION, **retired})

    error = body["error"]
    assert status == 422
    assert isinstance(error, dict)
    assert error["details"] == [{"field": "body", "issue": "unknown field"}]


def test_an_empty_project_is_no_indexed_content_before_any_model_call(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A project with nothing indexed is ``409 no_indexed_content``, before any call."""
    session_id = _session(client, access, "empty")

    status, body = _ask(client, access, {"session_id": session_id, "message": QUESTION})

    assert status == 409
    assert _code(body) == "no_indexed_content"
    assert not service.chat.requests and not service.chat.gate_requests
    assert service.retrieval.request is None


def test_an_unreachable_model_is_llm_unavailable_and_stores_no_answer(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """An unreachable model is ``503 llm_unavailable`` and stores no answer."""
    session_id = _session(client, access)
    service.chat.failure = HarborChatConnectionError("provider refused the connection")

    status, body = _ask(client, access, {"session_id": session_id, "message": QUESTION})

    assert status == 503
    assert _code(body) == "llm_unavailable"
    assert [
        item for item in _history(client, access, session_id) if item["role"] == "assistant"
    ] == []


def test_an_unknown_session_is_not_found(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """An unknown session is ``404 not_found``, before any model call."""
    status, body = _ask(client, access, {"session_id": "ses_nope", "message": QUESTION})

    assert status == 404
    assert _code(body) == "not_found"
    assert not service.chat.requests and not service.chat.gate_requests


def test_the_session_projects_top_k_applies_live(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A change to the project's ``top_k`` applies to the session's next question."""
    session_id = _session(client, access)
    service.settings_overrides.overrides = {"project:demo": 2, "tenant": 7}

    _ask(client, access, {"session_id": session_id, "message": QUESTION})
    first = service.retrieval.request.top_k  # type: ignore[union-attr]
    service.settings_overrides.overrides = {"project:demo": 3, "tenant": 7}
    _ask(client, access, {"session_id": session_id, "message": QUESTION})
    second = service.retrieval.request.top_k  # type: ignore[union-attr]

    assert (first, second) == (2, 3)


def test_a_one_off_question_reads_its_one_projects_top_k(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A one-off question reads the ``top_k`` of its one project."""
    service.settings_overrides.overrides = {"project:demo": 2, "tenant": 7}

    _ask(client, access, {"message": QUESTION, "project_ids": ["demo"]})

    assert service.retrieval.request.top_k == 2  # type: ignore[union-attr]


def test_the_completion_equals_the_newest_history_message(
    client: TestClient, access: AccessFixture
) -> None:
    """The completion is the newest message of the session's history, after the question."""
    session_id = _session(client, access)

    _, body = _ask(client, access, {"session_id": session_id, "message": QUESTION})
    history = _history(client, access, session_id)

    newest, question = history[0], history[1]
    assert newest["message_id"] == body["completion_id"]
    assert newest["content"] == body["answer"]
    assert newest["citations"] == body["citations"]
    assert newest["trace_id"] == body["trace_id"]
    assert newest["mode"] == body["mode"] == "classic"
    assert (question["role"], question["content"]) == ("user", QUESTION)


def test_an_idempotent_retry_replays_the_same_bytes_without_a_model_call(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """A retry under the same key replays the stored bytes without a model call."""
    session_id = _session(client, access)
    body = {"session_id": session_id, "message": QUESTION, "mode": "classic", "stream": False}

    first = client.post(
        COMPLETIONS,
        json=body,
        headers={**auth(access), "Idempotency-Key": KEY, "X-Trace-Id": TRACE},
    )
    second = client.post(
        COMPLETIONS,
        json=body,
        headers={**auth(access), "Idempotency-Key": KEY, "X-Trace-Id": "0" * 31 + "1"},
    )

    assert (first.status_code, second.status_code) == (200, 200)
    assert first.content == second.content
    assert (first.headers["Idempotency-Replayed"], second.headers["Idempotency-Replayed"]) == (
        "false",
        "true",
    )
    assert len(service.chat.requests) == 1
    assert len(service.chat.gate_requests) == 1
    history = _history(client, access, session_id)
    assert [item["role"] for item in history] == ["assistant", "user"]
    assert history[0]["message_id"] == second.json()["completion_id"]
    assert history[0]["trace_id"] == second.json()["trace_id"] == TRACE


@pytest.mark.parametrize(
    "change",
    [{"message": "Who knows Rust?"}, {"mode": "instant"}, {"session_id": None}],
    ids=["message", "mode", "session"],
)
def test_the_same_key_with_a_different_body_is_refused(
    client: TestClient, service: MockAppService, change: dict[str, object], access: AccessFixture
) -> None:
    """The same idempotency key with a different body fails on ``Idempotency-Key``."""
    session_id = _session(client, access)
    other_session = _session(client, access)
    body = {"session_id": session_id, "message": QUESTION}
    first = client.post(COMPLETIONS, json=body, headers={**auth(access), "Idempotency-Key": KEY})
    changed = {**body, **change}
    if change.get("session_id", "") is None:
        changed["session_id"] = other_session

    status, error = _ask(client, access, changed, **{"Idempotency-Key": KEY})

    assert first.status_code == 200
    assert status == 422
    assert _code(error) == "validation_error"
    assert _field(error) == "Idempotency-Key"
    assert len(service.chat.requests) == 1


def test_an_out_of_scope_question_is_an_ordinary_answer_without_citations(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """An out-of-scope question gets a stored answer with no citations and no answer call."""
    session_id = _session(client, access)
    service.chat.scope = "unsupported"

    status, body = _ask(client, access, {"session_id": session_id, "message": "Write a snake game"})

    assert status == 200, body
    assert set(body) == COMPLETION_FIELDS
    assert body["citations"] == []
    assert body["answer"]
    assert not service.chat.requests
    assert (body["usage"]["prompt_tokens"], body["usage"]["completion_tokens"]) == (2, 1)  # type: ignore[index]
    assert _history(client, access, session_id)[0]["message_id"] == body["completion_id"]


def test_the_fixture_answer_cites_out_of_order_and_beyond_retrieval() -> None:
    """The fixture answer cites out of order and beyond retrieval, as the tests above need."""
    assert MARKER.findall(ANSWER) == ["2", "1", "9", "2"]


def test_a_reader_of_another_tenant_cannot_use_its_session(
    client: TestClient, service: MockAppService, access: AccessFixture
) -> None:
    """Another tenant's reader gets 404 for the session, and no model call is made."""
    session_id = _session(client, access)

    response = client.post(
        COMPLETIONS,
        json={"session_id": session_id, "message": QUESTION},
        headers=auth(access, "globex.reader"),
    )

    assert response.status_code == 404
    assert not service.chat.requests
