"""The leak matrix's tables cover every route, and the stack mode's parts behave.

These run without any service: the requests and expected statuses are checked against the
route registry and the routes the app serves, and the keys file, the commands and the
pacing of the stack mode are checked on synthetic values. Each security test names the
mutant it kills.
"""

from __future__ import annotations

import itertools
import json
import math
import re
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from e2e_expected import (
    EXPECTED_STATUS,
    PUBLIC_ROUTES_IN_MATRIX,
    STACK_STATUS,
    expected_code,
    expected_sources,
    expected_status,
)
from e2e_in_process import IN_PROCESS_CACHE_TTL
from e2e_stack import (
    REPOSITORY_ROOT,
    PacedTransport,
    Pacer,
    Pacing,
    key_users,
    keys_file_path,
    read_keys_file,
    require_canary_data,
    stack_endpoint,
)
from e2e_target import (
    COLUMNS,
    HR_SESSION_ATTEMPTS,
    HR_SESSION_TITLE,
    KEY_NAMES,
    MATRIX_REQUESTS,
    SCOPE_PICKS,
    SESSION_QUESTION,
    UNKNOWN_ID,
    Column,
    CorpusIds,
    Credentials,
    E2eEndpoint,
    E2eMode,
    E2eTarget,
    holds_employees_answer,
    item_sources,
    text_sources,
)
from fastapi import FastAPI

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import api_routes
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations.contract import (
    OPERATIONS,
    PUBLIC_ROUTE_PATHS,
    PUBLIC_ROUTES,
    RouteClass,
    TargetCheck,
)
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    TENANT_A,
    TENANT_B,
    canary_documents,
    canary_superseded_text,
)
from harborrag_engine.security.access_service import MAX_CACHE_TTL
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.unit, pytest.mark.acl]

PLACEHOLDER = re.compile(r"\{[a-z_]+(?::([a-z]+))?\}")
"""A path parameter of a route or request template, with its Starlette converter if any."""
READ_ONLY_POSTS = frozenset({"search", "create_chat_completion"})
"""Routes whose POST reads only, as the matrix sends them: no session, no idempotency key."""
STATE_FREE_WRITES = frozenset(
    {
        "create_user",
        "create_group",
        "add_member",
        "create_grant",
        "issue_key",
        "put_connection",
        "put_project",
        "start_ingestion",
        "retry_failures",
        "create_schedule",
        "patch_schedule",
        "patch_settings",
    }
)
"""Writes whose matrix request the use case refuses: a duplicate, an unknown reference, a
precondition on an unknown ID, an empty filter, a schema refusal or a dry run."""


@pytest.fixture
def served() -> dict[str, tuple[frozenset[str], str]]:
    """Return the methods and path of every route the app serves, by route name."""
    app: FastAPI = create_fastapi_app(ApiSettings())
    routes = {
        route.name: (frozenset(route.methods), route.path) for route in api_routes(app.routes)
    }
    routes.update(
        {
            name: (frozenset({"GET"}), path)
            for name, path in PUBLIC_ROUTE_PATHS.items()
            if name not in routes
        }
    )
    return routes


def test_matrix_requests_cover_every_route() -> None:
    """``MATRIX_REQUESTS`` has a request for every operation and public route, and no other.

    Mutant killed: a new route without a matrix request, which the matrix would never send.
    """
    assert set(MATRIX_REQUESTS) == set(OPERATIONS) | set(PUBLIC_ROUTES)


def test_matrix_requests_use_each_routes_method_and_path(
    served: dict[str, tuple[frozenset[str], str]],
) -> None:
    """Each request uses a method its route serves, on a path its route matches.

    Mutant killed: a request sent to another route, so its cell tests the wrong one.
    """
    wrong: list[str] = []
    for name, variants in MATRIX_REQUESTS.items():
        methods, template = served[name]
        pattern = route_pattern(template)
        for variant, request in variants.items():
            path = PLACEHOLDER.sub("x", request.path)
            if request.method not in methods or not pattern.fullmatch(path):
                wrong.append(f"{name} ({variant}): {request.method} {request.path}")

    assert wrong == []


def route_pattern(template: str) -> re.Pattern[str]:
    """Return the pattern of the paths a route template serves.

    Literal parts match only themselves, so the dot of ``/openapi.json`` is no wildcard. A
    parameter matches one segment, or several for the ``path`` converter.

    Args:
        template: The route's path, such as ``/v1/sources/{source_id}``.

    Returns:
        A pattern to ``fullmatch`` against a request path.
    """
    parts: list[str] = []
    end = 0
    for parameter in PLACEHOLDER.finditer(template):
        parts.append(re.escape(template[end : parameter.start()]))
        parts.append(".+" if parameter.group(1) == "path" else "[^/]+")
        end = parameter.end()
    parts.append(re.escape(template[end:]))
    return re.compile("".join(parts))


@pytest.mark.parametrize(
    ("template", "path", "matches"),
    [
        ("/openapi.json", "/openapi.json", True),
        ("/openapi.json", "/openapiXjson", False),
        ("/v1/sources/{source_id}", "/v1/sources/x", True),
        ("/v1/sources/{source_id}", "/v1/sources/x/y", False),
        ("/v1/files/{file_path:path}", "/v1/files/a/b", True),
    ],
)
def test_route_pattern_matches_only_the_routes_paths(
    template: str, path: str, *, matches: bool
) -> None:
    """A route's pattern takes its literal text as written and each parameter's segments.

    Mutant killed: an unescaped template, under which ``/openapi.json`` matches a request
    to another path.
    """
    assert (route_pattern(template).fullmatch(path) is not None) is matches


def test_expected_table_covers_every_request_and_column() -> None:
    """Every matrix request has one expected status per column, and no stale row exists.

    Mutant killed: an expected row left behind for a request the matrix no longer sends,
    which would hide that its route lost its cells.
    """
    requests = {
        (name, variant) for name, variants in MATRIX_REQUESTS.items() for variant in variants
    }

    assert set(EXPECTED_STATUS) == requests
    assert set(STACK_STATUS) <= requests
    assert {len(row) for row in EXPECTED_STATUS.values()} == {len(COLUMNS)}


def _class_rule(name: str, column: Column) -> int | None:
    """Return the status the route class alone decides for a column, or ``None`` if it does not.

    No key and a bad key are 401 on every ``/v1`` route, and naming another tenant is 404.
    On a tenant-checked admin route a key whose grants reach the tenant without the role
    is 403, and a key with no grant there is 404.
    """
    access = OPERATIONS[name].access
    if column in {Column.NO_KEY, Column.BAD_KEY}:
        return 401
    if column is Column.TENANT_B_AS_TENANT_A:
        return 404
    tenant_admin_route = (
        access.route_class is RouteClass.ADMIN and access.target is TargetCheck.TENANT
    )
    if not tenant_admin_route or column is Column.ADMIN:
        return None
    return 404 if column is Column.NO_GROUP else 403


def test_expected_table_agrees_with_the_route_class() -> None:
    """Every cell the route class decides holds that status; public rows answer everyone alike.

    Mutant killed: an expected row that would let a reader through an admin route, or a
    missing key through any route.
    """
    disagreeing = [
        f"{name} ({variant}) as {column}"
        for (name, variant), row in EXPECTED_STATUS.items()
        if name in OPERATIONS
        for column, status in zip(COLUMNS, row, strict=True)
        if (rule := _class_rule(name, column)) is not None and rule != status
    ]

    assert disagreeing == []
    assert all(len(set(EXPECTED_STATUS[(name, "plain")])) == 1 for name in PUBLIC_ROUTES_IN_MATRIX)


def test_unsafe_requests_name_nothing_that_exists() -> None:
    """Every request that may write names an unknown ID or is one the use case refuses.

    Mutant killed: a matrix request that deletes or changes a corpus record, which would
    make the matrix change state.
    """
    unsafe = [
        f"{name} ({variant})"
        for name, variants in MATRIX_REQUESTS.items()
        for variant, request in variants.items()
        if request.method != "GET"
        and name not in READ_ONLY_POSTS | STATE_FREE_WRITES
        and UNKNOWN_ID not in request.path
        and variant != "unknown"
    ]

    assert unsafe == []


@pytest.mark.parametrize(
    ("status", "variant", "code"),
    [
        (401, "plain", "unauthenticated"),
        (403, "plain", "forbidden"),
        (403, "graph", "graph_search_closed"),
        (404, "unknown", "not_found"),
        (200, "plain", None),
    ],
)
def test_expected_codes_follow_the_status(status: int, variant: str, code: str | None) -> None:
    """Every refusal's code follows its status, and graph search names its own.

    Mutant killed: the graph refusal expected as a plain ``forbidden``, so a route that
    refuses graph search for the wrong reason would pass.
    """
    assert expected_code("search", variant, status) == code


def test_stack_rows_replace_the_in_process_ones() -> None:
    """``/readyz`` answers 503 in process, where Temporal is closed, and 200 on a stack.

    Mutant killed: the stack rows ignored, so a stack run expects the in-process 503 and a
    healthy stack fails while a broken one passes.
    """
    assert expected_status("readyz", "plain", Column.ADMIN, E2eMode.IN_PROCESS) == 503
    assert expected_status("readyz", "plain", Column.ADMIN, E2eMode.STACK) == 200


def test_scope_picks_follow_the_corpus() -> None:
    """Each corpus key reads its in-scope source and never its out-of-scope one.

    Mutant killed: an out-of-scope pick the key can read, which turns that column's
    out-of-scope cells into in-scope ones that still expect 404.
    """
    sources = {source.key: source.canary for source in CANARY_CORPUS.sources}
    expected = {item.key_name: item for item in CANARY_CORPUS.expected}
    for name in KEY_NAMES:
        pick = SCOPE_PICKS[Column(name)]
        if expected[name].must_find:
            assert sources[pick.source] in expected[name].must_find, name
        assert sources[pick.other_source] in expected[name].never_find, name


def _keys_payload(**changes: object) -> dict[str, object]:
    """Return a synthetic keys file payload, as the canary reset writes it."""
    payload: dict[str, object] = {
        "version": 1,
        "environment": "dev",
        "issued_at": "2026-12-01T00:00:00+00:00",
        "expires_at": "2026-12-08T00:00:00+00:00",
        "tenants": [TENANT_A, TENANT_B],
        "keys": {name: f"synthetic-{index}" for index, name in enumerate(KEY_NAMES)},
        "admin_keys": {TENANT_A: "synthetic-admin-1", TENANT_B: "synthetic-admin-2"},
        "project_ids": {"canary-project-a": "canary-project-a"},
        "source_ids": {"employees": "src_1"},
        "snapshot": "0" * 64,
    }
    payload.update(changes)
    return payload


@pytest.fixture
def keys_file(tmp_path: Path) -> Iterator[Path]:
    """Yield where a test writes its keys file."""
    yield tmp_path / "keys.json"


def test_keys_file_is_read_before_it_expires(keys_file: Path) -> None:
    """A current keys file gives every corpus key and both acting admins, unprinted.

    Mutant killed: a keys file whose repr shows the raw keys, which a failing assertion
    would print.
    """
    keys_file.write_text(json.dumps(_keys_payload()), encoding="utf-8")

    read = read_keys_file(keys_file, now=datetime(2026, 12, 2, tzinfo=UTC))

    assert set(read.keys) == set(KEY_NAMES)
    assert set(read.admin_keys) == {TENANT_A, TENANT_B}
    assert "synthetic" not in repr(read)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"expires_at": "2026-12-01T12:00:00+00:00"}, "expired"),
        ({"expires_at": None}, "lacks an expiry"),
        ({"expires_at": "malformed"}, "invalid expiry"),
        ({"expires_at": "2026-12-08T00:00:00"}, "timezone"),
        ({"environment": "prod"}, "dev keys file"),
        ({"keys": {"hr.user": "synthetic"}}, "lacks corpus keys"),
        (
            {"admin_keys": {TENANT_A: "synthetic-admin-1"}},
            f"admin keys of tenants: \\['{TENANT_B}'\\]",
        ),
        ({"admin_keys": "synthetic"}, "mapping of strings"),
    ],
    ids=[
        "expired",
        "missing-expiry",
        "invalid-expiry",
        "naive-expiry",
        "not-dev",
        "missing-keys",
        "missing-admin-key",
        "malformed",
    ],
)
def test_keys_file_is_refused_when_stale_or_foreign(
    keys_file: Path, changes: dict[str, object], message: str
) -> None:
    """An expired, non-dev, incomplete or malformed keys file is refused, naming no key.

    Mutant killed: a stack run with expired keys, which fails every cell with 401 instead
    of saying the tenants need a reset.
    """
    keys_file.write_text(json.dumps(_keys_payload(**changes)), encoding="utf-8")

    with pytest.raises(ValueError, match=message) as refused:
        read_keys_file(keys_file, now=datetime(2026, 12, 2, tzinfo=UTC))

    assert "synthetic" not in str(refused.value)


def test_keys_file_resolves_at_the_checkout_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A relative keys file is read under the checkout root, wherever pytest started.

    Mutants killed: a relative keys file read from the working directory; a checkout root
    one folder off, where the commands' relative paths name nothing.
    """
    monkeypatch.chdir(tmp_path)

    assert (REPOSITORY_ROOT / "pyproject.toml").is_file()
    assert keys_file_path({}) == REPOSITORY_ROOT / ".harborrag/acl-canary/keys.json"
    assert (
        keys_file_path({"HARBORRAG_E2E_KEYS_FILE": "other.json"}) == REPOSITORY_ROOT / "other.json"
    )
    assert keys_file_path({"HARBORRAG_E2E_KEYS_FILE": "/abs/keys.json"}) == Path("/abs/keys.json")


class CountedStores:
    """Stores that report fixed audit and point counts, for the stack's data check.

    Args:
        audit_rows: Audit rows the control database holds.
        points: Points CANARY-TENANT-A's collection holds.
    """

    def __init__(self, audit_rows: int, points: int) -> None:
        """Set the counts returned by the two store probes."""
        self._audit_rows = audit_rows
        self._points = points

    async def audit_count(self, action: str | None = None) -> int:
        """Return the fixed audit row count."""
        del action
        return self._audit_rows

    async def point_count(self, tenant_id: str) -> int:
        """Return the fixed point count."""
        del tenant_id
        return self._points


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("audit_rows", "points", "message"),
    [(0, 9, "no audit row"), (4, 0, "no canary point")],
    ids=["other-database", "other-namespace"],
)
async def test_stack_run_refuses_stores_the_canary_reset_never_filled(
    audit_rows: int, points: int, message: str
) -> None:
    """A stack run whose settings name an empty database or namespace stops before any test.

    Mutant killed: no data check, so every "audit unchanged" check counts zero rows and
    passes untested.
    """
    with pytest.raises(ValueError, match=message):
        await require_canary_data(CountedStores(audit_rows, points))

    await require_canary_data(CountedStores(4, 9))


class Clock:
    """A monotonic clock that moves only when the transport sleeps or the stack answers."""

    def __init__(self, now: float = 0.0) -> None:
        """Start at ``now`` with no recorded sleeps."""
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Move the clock instead of waiting."""
        self.slept.append(seconds)
        self.now += seconds


class Answer(httpx.AsyncBaseTransport):
    """A stack that answers 200 to every request after a fixed latency.

    Args:
        clock: The clock each answer moves by ``latency``.
        latency: Seconds each answer takes.
    """

    def __init__(self, clock: Clock, latency: float = 0.0) -> None:
        """Answer on ``clock``; ``received`` notes when each request came."""
        self._clock = clock
        self._latency = latency
        self.received: list[float] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Note the request's arrival, then answer 200 once the latency has passed."""
        self.received.append(self._clock.now)
        self._clock.now += self._latency
        return httpx.Response(200)


def _request(path: str, key: str | None = None) -> httpx.Request:
    """Return a GET of ``path`` on a stack, presenting ``key`` when one is given."""
    headers = {} if key is None else {"Authorization": f"Bearer {key}"}
    return httpx.Request("GET", f"http://stack{path}", headers=headers)


def _paced(clock: Clock, pacing: Pacing = Pacing()) -> PacedTransport:
    """Return a transport paced on ``clock`` by a pacer of its own."""
    return PacedTransport(Answer(clock), Pacer(pacing, clock=clock, sleep=clock.sleep))


@pytest.mark.asyncio
async def test_paced_transport_keeps_under_every_window() -> None:
    """A paced user keeps under its rate per second, the chat rate and the capacity spacing.

    Chat completions and searches take the per-minute capacity; chat sessions do not.

    Mutants killed: pacing that ignores the chat rate, so a stack run's chat cells answer
    429; searches left out of the capacity routes, so a search poll answers 429; chat
    sessions held back as if they took the per-minute capacity.
    """
    clock = Clock()
    transport = _paced(clock, Pacing(per_second=10, chat_per_second=1, per_minute=120))
    sent: list[float] = []
    for path in (
        "/v1/me",
        "/v1/me",
        "/v1/chat/completions",
        "/v1/chat/completions",
        "/v1/search",
        "/v1/chat/sessions",
        "/v1/chat/sessions",
    ):
        await transport.handle_async_request(_request(path))
        sent.append(clock.now)

    assert sent == [0.0, 0.0, 0.0, 1.0, 1.5, 1.5, 1.5]
    slow = _paced(clock, Pacing(per_second=2))
    started = clock.now
    for _ in range(3):
        await slow.handle_async_request(_request("/v1/me"))
    assert clock.now - started == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("latency", [0.0, 0.5, 2.0])
async def test_pacer_search_poll_after_a_full_minute_searches_within_the_ttl_slack(
    latency: float,
) -> None:
    """A search poll every 0.25 s still searches between the cache TTL and the deadline.

    The revoke demo polls hr.user's search for the cache TTL plus 5 s, 65 s on a stack,
    and the revocation shows only once the TTL has passed. Here hr.user first sends the
    50 searches of a whole minute, from just before a calendar minute ends. The searches
    then go at most ``max(1.2, latency + 0.25)`` seconds apart, one of them inside the
    slack, and no calendar minute, the stack's fixed window, holds more than 50.

    Mutant killed: a per-minute budget spent in one burst, which holds the next search
    until the first leaves the window, past the demo's deadline.
    """
    clock = Clock(59.9)
    stack = Answer(clock, latency)
    transport = PacedTransport(stack, Pacer(clock=clock, sleep=clock.sleep))
    for _ in range(50):
        await transport.handle_async_request(_request("/v1/search"))
    revoked = clock.now
    while clock.now < revoked + 65:
        await transport.handle_async_request(_request("/v1/search"))
        await clock.sleep(0.25)

    gaps = [later - earlier for earlier, later in itertools.pairwise(stack.received)]
    polls = [at - revoked for at in stack.received if at >= revoked]
    minutes = Counter(math.floor(at / 60) for at in stack.received)
    assert max(gaps) == pytest.approx(max(1.2, latency + 0.25))
    assert any(60 <= at <= 65 - latency for at in polls)
    assert max(minutes.values()) <= 50


@pytest.mark.asyncio
async def test_pacer_paces_both_keys_of_acl_admin_as_one_user(keys_file: Path) -> None:
    """CANARY-TENANT-A's acting admin and the acl.admin key share one user's capacity spacing.

    The stack counts a user's requests together, whichever key sends them, and both keys
    act as acl.admin@example.com. hr.user's key is never held back by them, and the pacer
    keeps no raw key.

    Mutant killed: windows kept per client, so two clients of one user send twice the
    user's per-minute capacity and the stack answers 429.
    """
    keys_file.write_text(json.dumps(_keys_payload()), encoding="utf-8")
    read = read_keys_file(keys_file, now=datetime(2026, 12, 2, tzinfo=UTC))
    clock = Clock()
    pacer = Pacer(Pacing(per_minute=60), key_users(read), clock=clock, sleep=clock.sleep)
    admin, acl, hr = (PacedTransport(Answer(clock), pacer) for _ in range(3))
    sent: list[float] = []
    for transport, key in (
        (admin, read.admin_keys[TENANT_A]),
        (acl, read.keys["acl.admin"]),
        (hr, read.keys["hr.user"]),
        (admin, read.admin_keys[TENANT_A]),
    ):
        await transport.handle_async_request(_request("/v1/search", key))
        sent.append(clock.now)

    assert sent == [0.0, 1.0, 1.0, 2.0]
    assert "synthetic" not in repr(vars(pacer))


def _message(role: str, content: str, cited: str | None = None) -> dict[str, object]:
    """Return a stored message as the API lists it, citing one corpus source's canary."""
    snippets = [] if cited is None else [canary_documents(CANARY_CORPUS.source(cited))[0].text]
    return {
        "role": role,
        "content": content,
        "citations": [{"snippet": snippet} for snippet in snippets],
        "redacted": False,
    }


QUESTION = _message("user", SESSION_QUESTION)
EMPLOYEES_ANSWER = _message("assistant", "The EMPLOYEES note [1].", "employees")
RECRUITING_ANSWER = _message("assistant", "The RECRUITING note [1].", "recruiting")
REDACTED_ANSWER = {**_message("assistant", ""), "redacted": True}


@pytest.mark.parametrize(
    ("messages", "reused"),
    [
        ([EMPLOYEES_ANSWER, QUESTION], True),
        ([REDACTED_ANSWER, QUESTION], False),
        ([{**EMPLOYEES_ANSWER, "redacted": True}, QUESTION], False),
        ([EMPLOYEES_ANSWER, _message("user", "CANARY-RECRUITING")], False),
        ([RECRUITING_ANSWER, QUESTION], False),
        ([QUESTION], False),
        ([EMPLOYEES_ANSWER, QUESTION, REDACTED_ANSWER, QUESTION], True),
        ([RECRUITING_ANSWER, QUESTION, EMPLOYEES_ANSWER, QUESTION], False),
        ([QUESTION, EMPLOYEES_ANSWER, QUESTION], False),
    ],
    ids=[
        "employees-answer",
        "redacted",
        "redacted-flag",
        "other-question",
        "no-employees-citation",
        "unanswered",
        "after-older-turns",
        "older-answer-only",
        "question-unanswered-again",
    ],
)
def test_holds_employees_answer_only_for_the_question_and_an_answer_citing_employees(
    messages: list[dict[str, object]], reused: bool
) -> None:
    """hr.user's session serves while its newest turn is the question and an EMPLOYEES answer.

    A redacted answer, as the API lists one made under other access, has no citations;
    the ``redacted`` flag alone also refuses it. Older turns do not count either way.

    Mutant killed: hr.user's session reused whatever it asked or however it reads now, or
    for an older answer, so every stack run's ``hr_session`` cell fails for lack of EMPLOYEES.
    """
    assert holds_employees_answer(messages) is reused


class _ChatApi:
    """hr.user's chat API: its sessions and the answer each completion stores, in turn.

    Attributes:
        answers: What each completion stores after ``QUESTION``, in order.
        sessions: Each session's title and messages, newest message first, by session ID
            in the order made.
        requests: The method and path of every request served, in order.
    """

    def __init__(
        self,
        answers: list[dict[str, object]],
        sessions: dict[str, tuple[str, list[dict[str, object]]]] | None = None,
    ) -> None:
        self.answers = answers
        self.sessions = dict(sessions or {})
        self.requests: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer one request as the API would, newest session first, and record it."""
        call = (request.method, request.url.path)
        self.requests.append(call)
        match call:
            case ("GET", "/v1/chat/sessions"):
                newest_first = reversed(self.sessions.items())
                body: object = {
                    "items": [
                        {"session_id": sid, "title": title} for sid, (title, _) in newest_first
                    ]
                }
            case ("POST", "/v1/chat/sessions"):
                self.sessions["ses_new"] = (json.loads(request.content)["title"], [])
                body = {"session_id": "ses_new"}
            case ("POST", "/v1/chat/completions"):
                messages = self.sessions[json.loads(request.content)["session_id"]][1]
                messages[:0] = [self.answers.pop(0), QUESTION]
                body = {}
            case ("GET", path) if path.endswith("/messages"):
                body = {"items": self.sessions[path.split("/")[-2]][1]}
            case _:
                return httpx.Response(404)
        return httpx.Response(200, json=body)

    def count(self, method: str, path: str) -> int:
        """Return how many requests had ``method`` and ``path``."""
        return self.requests.count((method, path))


def _hr_session_target(api: _ChatApi) -> E2eTarget:
    """Return a stack target whose hr.user is served by ``api``."""
    return E2eTarget(
        E2eMode.STACK,
        Credentials({"hr.user": "synthetic"}, {}),
        CorpusIds({}, {}),
        E2eEndpoint("http://stack", lambda: httpx.MockTransport(api), timedelta(seconds=60)),
        Mock(),
    )


async def _hr_session(api: _ChatApi) -> str:
    """Return the session ``_hr_session`` picks for hr.user over ``api``."""
    target = _hr_session_target(api)
    try:
        return await target._hr_session()
    finally:
        await target.aclose()


@pytest.mark.asyncio
async def test_hr_session_new_session_with_an_employees_answer_is_used() -> None:
    """A session made for the run, titled for later runs, serves once its answer cites EMPLOYEES."""
    api = _ChatApi([EMPLOYEES_ANSWER])

    assert await _hr_session(api) == "ses_new"
    assert api.sessions["ses_new"][0] == HR_SESSION_TITLE
    assert api.count("POST", "/v1/chat/completions") == 1


@pytest.mark.asyncio
async def test_hr_session_answer_without_employees_is_asked_again() -> None:
    """One answer citing no EMPLOYEES passage is asked again in the same session.

    Mutant killed: setup stopped at the first such answer, so one flaky answer of the
    stack's chat model failed the whole matrix.
    """
    api = _ChatApi([RECRUITING_ANSWER, EMPLOYEES_ANSWER])

    assert await _hr_session(api) == "ses_new"
    assert api.count("POST", "/v1/chat/sessions") == 1
    assert api.count("POST", "/v1/chat/completions") == 2


@pytest.mark.asyncio
async def test_hr_session_without_an_employees_answer_is_refused_after_the_attempts() -> None:
    """Answers that never cite EMPLOYEES stop the run with the cause after a bounded number.

    Mutant killed: the session returned unchecked, so a stack whose model cites no
    EMPLOYEES passage fails the ``hr_session`` cell with a false "lacks employees"; or
    setup asked without bound.
    """
    api = _ChatApi([RECRUITING_ANSWER] * (HR_SESSION_ATTEMPTS + 1))

    with pytest.raises(LookupError, match="got no answer citing an employees passage"):
        await _hr_session(api)
    assert api.count("POST", "/v1/chat/completions") == HR_SESSION_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "left",
    [[], [RECRUITING_ANSWER, QUESTION], [REDACTED_ANSWER, QUESTION], [QUESTION]],
    ids=["unused", "no-employees-citation", "redacted", "question-only"],
)
async def test_hr_session_resumes_the_session_an_earlier_run_left(
    left: list[dict[str, object]],
) -> None:
    """A run asks in the titled session an earlier run left rather than in a new one.

    Mutant killed: each run made a new session, so every run that failed in setup left one
    more session no later run uses, and no route deletes it.
    """
    api = _ChatApi([EMPLOYEES_ANSWER], {"ses_left": (HR_SESSION_TITLE, list(left))})

    assert await _hr_session(api) == "ses_left"
    assert api.count("POST", "/v1/chat/sessions") == 0
    assert api.count("POST", "/v1/chat/completions") == 1


@pytest.mark.asyncio
async def test_hr_session_reuses_a_titled_session_holding_the_answer_without_asking() -> None:
    """A titled session whose newest turn already cites EMPLOYEES serves with no new turn."""
    api = _ChatApi([], {"ses_left": (HR_SESSION_TITLE, [EMPLOYEES_ANSWER, QUESTION])})

    assert await _hr_session(api) == "ses_left"
    assert api.count("POST", "/v1/chat/completions") == 0


@pytest.mark.asyncio
async def test_hr_session_never_asks_in_a_session_the_suite_did_not_make() -> None:
    """hr.user's other sessions, such as a person's on a shared stack, get no new turn.

    Mutant killed: setup asked in any unused session of hr.user's, so it wrote into a
    conversation a person started.
    """
    api = _ChatApi([EMPLOYEES_ANSWER], {"ses_person": ("", [])})

    assert await _hr_session(api) == "ses_new"
    assert api.sessions["ses_person"][1] == []


def test_context_cache_ttl_defaults_to_and_is_capped_at_60_seconds() -> None:
    """A stack reuses a key's context for 60 seconds by default and never longer.

    That bounds how long the admin and chat-session routes answer from a cached context
    after a grant or the permission store changes. The in-process world uses 2 seconds.

    Mutant killed: a default or a cap above 60 seconds, which lets a revoked grant or a
    store outage go unseen for longer than the documented minute.
    """
    field = RuntimeSettings.model_fields["access_cache_ttl_seconds"]
    caps = [rule.le for rule in field.metadata if hasattr(rule, "le")]

    assert field.default == 60
    assert caps == [60]
    assert IN_PROCESS_CACHE_TTL < timedelta(seconds=field.default)


def test_stack_waits_for_the_longest_cache_time_whatever_the_checkout_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stack run waits out the 60 seconds no stack may pass, not the checkout's setting.

    Mutant killed: the checkout's ``HARBORRAG_ACCESS_CACHE_TTL_SECONDS`` taken for the
    stack's, so a checkout that sets 5 seconds fails a stack that rightly takes 60 to drop
    a revoked key.
    """
    monkeypatch.setenv("HARBORRAG_ACCESS_CACHE_TTL_SECONDS", "5")

    assert stack_endpoint("http://stack.invalid", Pacer()).cache_ttl == MAX_CACHE_TTL


@pytest.mark.parametrize(
    ("operation", "variant", "column", "allowed", "required"),
    [
        ("search", "whole", Column.HR, {"employees", "recruiting"}, {"employees", "recruiting"}),
        ("search", "in_scope", Column.ENG, {"tech"}, {"tech"}),
        ("read_evidence", "in_scope", Column.SERVICE, {"tech"}, {"tech"}),
        (
            "list_searchable_connections",
            "in_scope",
            Column.HR,
            {"employees", "recruiting"},
            {"employees", "recruiting"},
        ),
        ("create_chat_completion", "in_scope", Column.ENG, {"arch"}, set()),
        (
            "list_conversation_messages",
            "hr_session",
            Column.HR,
            {"employees", "recruiting"},
            {"employees"},
        ),
        ("search", "whole", Column.NO_GROUP, set(), set()),
    ],
)
def test_expected_sources_follow_the_grants_and_the_names(
    operation: str, variant: str, column: Column, allowed: set[str], required: set[str]
) -> None:
    """A success may come only from the sources the key reads, and from the one it names.

    Mutant killed: a narrowed request allowed the key's whole scope, so a narrowing that
    the engine widens within the grants would pass.
    """
    rule = expected_sources(operation, variant, column)

    assert rule is not None
    assert rule.allowed == frozenset(allowed)
    assert rule.required == frozenset(required)


def test_each_result_names_its_own_sources() -> None:
    """Each hit and citation is read on its own, so a foreign or mixed result stands out.

    Mutant killed: the texts of all results read in one pass, so a hit with no source
    phrase passes while the other hits name the required sources.
    """
    employees = canary_documents(CANARY_CORPUS.source("employees"))[0].text
    tech = canary_documents(CANARY_CORPUS.source("tech"))[0].text
    foreign = "Quarterly planning note of the platform team."
    search = {"items": [{"text": employees}, {"text": foreign}, {"text": f"{employees} {tech}"}]}
    chat = {"citations": [{"snippet": tech}, {"snippet": foreign}]}

    assert item_sources("search", search) == [
        frozenset({"employees"}),
        frozenset(),
        frozenset({"employees", "tech"}),
    ]
    assert item_sources("create_chat_completion", chat) == [frozenset({"tech"}), frozenset()]


def test_sources_are_read_from_each_texts_own_words() -> None:
    """A canary, a note and a superseded version each name their source in their text.

    Mutant killed: a source pattern that reads canary documents only, so a leak of
    token-less notes would go unseen by the source check.
    """
    texts = [canary_superseded_text(document, 1) for document in CANARY_CORPUS.documents[:1]]
    texts += [document.text for document in CANARY_CORPUS.documents]

    found = {text: text_sources(text) for text in texts}

    assert all(len(sources) == 1 for sources in found.values())
    assert set().union(*found.values()) == {source.key for source in CANARY_CORPUS.sources}
