"""The leak matrix's tables cover every route, and the stack mode's parts behave.

These run without any service: the requests and expected statuses are checked against the
route registry and the routes the app serves, and the keys file, the commands and the
pacing of the stack mode are checked on synthetic values. Each security test names the
mutant it kills.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
    DEFAULT_POSTGRES_START_COMMAND,
    POSTGRES_STOP_VARIABLE,
    REPOSITORY_ROOT,
    PacedTransport,
    Pacing,
    keys_file_path,
    postgres_commands,
    read_keys_file,
    require_canary_data,
)
from e2e_target import (
    COLUMNS,
    KEY_NAMES,
    MATRIX_REQUESTS,
    SCOPE_PICKS,
    UNKNOWN_ID,
    Column,
    E2eMode,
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
    CBTW,
    TENANT_B,
    canary_documents,
    canary_superseded_text,
)
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.unit, pytest.mark.acl]

PLACEHOLDER = re.compile(r"\{[a-z_]+\}")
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
        "put_schedule",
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
        pattern = re.compile("^" + PLACEHOLDER.sub("[^/]+", template) + "$")
        for variant, request in variants.items():
            path = PLACEHOLDER.sub("x", request.path)
            if request.method not in methods or not pattern.match(path):
                wrong.append(f"{name} ({variant}): {request.method} {request.path}")

    assert wrong == []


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
    if column is Column.TENANT_B_AS_CBTW:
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
        "tenants": [CBTW, TENANT_B],
        "keys": {name: f"synthetic-{index}" for index, name in enumerate(KEY_NAMES)},
        "admin_keys": {CBTW: "synthetic-admin-1", TENANT_B: "synthetic-admin-2"},
        "project_ids": {"canary-project-a": "canary-project-a"},
        "source_ids": {"cpm": "src_1"},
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
    assert set(read.admin_keys) == {CBTW, TENANT_B}
    assert "synthetic" not in repr(read)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"expires_at": "2026-12-01T12:00:00+00:00"}, "expired"),
        ({"environment": "prod"}, "dev keys file"),
        ({"keys": {"hr.user": "synthetic"}}, "lacks corpus keys"),
        ({"admin_keys": "synthetic"}, "mapping of strings"),
    ],
    ids=["expired", "not-dev", "missing-keys", "malformed"],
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

    The root holds the compose file the stop and start commands name.

    Mutants killed: a relative keys file read from the working directory; a checkout root
    one folder off, where the commands' relative paths name nothing.
    """
    monkeypatch.chdir(tmp_path)

    assert (REPOSITORY_ROOT / "pyproject.toml").is_file()
    assert (REPOSITORY_ROOT / "deploy/compose/docker-compose.database.yml").is_file()
    assert keys_file_path({}) == REPOSITORY_ROOT / ".harborrag/acl-canary/keys.json"
    assert (
        keys_file_path({"HARBORRAG_E2E_KEYS_FILE": "other.json"}) == REPOSITORY_ROOT / "other.json"
    )
    assert keys_file_path({"HARBORRAG_E2E_KEYS_FILE": "/abs/keys.json"}) == Path("/abs/keys.json")


def test_postgres_commands_split_without_a_shell() -> None:
    """The stop and start commands are split into arguments, never run through a shell.

    Mutant killed: a command split on spaces, which breaks a quoted argument.
    """
    stop, start = postgres_commands({POSTGRES_STOP_VARIABLE: "docker stop 'pg one'"})

    assert stop == ["docker", "stop", "pg one"]
    assert start == DEFAULT_POSTGRES_START_COMMAND.split()


class _CountedStores:
    """Stores that report fixed audit and point counts, for the stack's data check.

    Args:
        audit_rows: Audit rows the control database holds.
        points: Points CANARY-CBTW's collection holds.
    """

    def __init__(self, audit_rows: int, points: int) -> None:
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
        await require_canary_data(_CountedStores(audit_rows, points))

    await require_canary_data(_CountedStores(4, 9))


class _Clock:
    """A monotonic clock that moves only when the transport sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Move the clock instead of waiting."""
        self.slept.append(seconds)
        self.now += seconds


class _Answer(httpx.AsyncBaseTransport):
    """A transport that answers 200 to every request."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Answer 200."""
        return httpx.Response(200)


@pytest.mark.asyncio
async def test_paced_transport_keeps_under_every_window() -> None:
    """A paced client sends at most its rate per second, chat and capacity routes included.

    Mutant killed: pacing that ignores the chat rate, so a stack run's chat cells answer 429.
    """
    clock = _Clock()
    transport = PacedTransport(
        _Answer(),
        Pacing(per_second=10, chat_per_second=1, per_minute=3),
        clock=clock,
        sleep=clock.sleep,
    )
    sent: list[float] = []
    for path in ("/v1/me", "/v1/me", "/v1/me", "/v1/chat/completions", "/v1/chat/completions"):
        await transport.handle_async_request(httpx.Request("GET", f"http://stack{path}"))
        sent.append(clock.now)
    for _ in range(2):
        await transport.handle_async_request(httpx.Request("GET", "http://stack/v1/chat/sessions"))
        sent.append(clock.now)

    assert sent[:5] == [0.0, 0.0, 0.0, 0.0, 1.0]
    assert sent[6] >= 60.0
    slow = PacedTransport(_Answer(), Pacing(per_second=2), clock=clock, sleep=clock.sleep)
    started = clock.now
    for _ in range(3):
        await slow.handle_async_request(httpx.Request("GET", "http://stack/v1/me"))
    assert clock.now - started == 1.0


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


@pytest.mark.parametrize(
    ("operation", "variant", "column", "allowed", "required"),
    [
        ("search", "whole", Column.HR, {"cpm", "rhr"}, {"cpm", "rhr"}),
        ("search", "in_scope", Column.ENG, {"tech"}, {"tech"}),
        ("read_evidence", "in_scope", Column.SERVICE, {"tech"}, {"tech"}),
        ("list_searchable_connections", "in_scope", Column.HR, {"cpm", "rhr"}, {"cpm", "rhr"}),
        ("create_chat_completion", "in_scope", Column.ENG, {"arch"}, set()),
        ("list_conversation_messages", "hr_session", Column.HR, {"cpm", "rhr"}, {"cpm"}),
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
    assert (rule.allowed, rule.required) == (allowed, required)


def test_each_result_names_its_own_sources() -> None:
    """Each hit and citation is read on its own, so a foreign or mixed result stands out.

    Mutant killed: the texts of all results read in one pass, so a hit with no source
    phrase passes while the other hits name the required sources.
    """
    cpm = canary_documents(CANARY_CORPUS.source("cpm"))[0].text
    tech = canary_documents(CANARY_CORPUS.source("tech"))[0].text
    foreign = "Quarterly planning note of the platform team."
    search = {"items": [{"text": cpm}, {"text": foreign}, {"text": f"{cpm} {tech}"}]}
    chat = {"citations": [{"snippet": tech}, {"snippet": foreign}]}

    assert item_sources("search", search) == [
        frozenset({"cpm"}),
        frozenset(),
        frozenset({"cpm", "tech"}),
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
