"""Every HTTP route, sent by every canary key, answers its expected status and leaks nothing.

The matrix sends ``MATRIX_REQUESTS`` as each column of ``COLUMNS``: the six corpus keys, no
key, a key with a wrong secret, and tenantb.user naming CANARY-TENANT-A. Each cell must answer
the status ``e2e_expected`` gives, with its error code, and no body may hold a token or note
the column must never find. The corpus has no ingestor key, so the matrix cannot tell the
ingestor-level admin routes from the admin-level ones; the key-check tests cover roles with
their own corpus. The other tests pin product decisions every route shares. Each security
test names the mutant it kills.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from app_test_access import envelope
from e2e_checks import assert_sources, document_markers
from e2e_expected import (
    CONTENT_ROUTES,
    EXPECTED_STATUS,
    expected_code,
    expected_sources,
    expected_status,
)
from e2e_in_process import METRICS_SCRAPE_TOKEN, OPS_PORT, closed_port, in_process_stores
from e2e_target import (
    COLUMNS,
    INVISIBLE_TENANT,
    KEY_NAMES,
    MATRIX_REQUESTS,
    Column,
    E2eMode,
    E2eTarget,
    MatrixRequest,
    content_tokens,
    list_items,
    text_sources,
    wait_for,
)
from fastapi import FastAPI

from harborrag_app.api.auth.access import api_routes
from harborrag_app.operations.contract import OPERATIONS, PUBLIC_ROUTE_PATHS
from harborrag_app.operations.scope import UNAUTHENTICATED
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.security.canary_corpus import TENANT_A

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.acl,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.xdist_group("acl_postgres"),
]

UNAUTHENTICATED_ENVELOPE = {
    "code": "unauthenticated",
    "message": UNAUTHENTICATED,
    "details": None,
}
MATRIX_CELLS = [
    pytest.param(operation, variant, column, id=f"{operation}-{variant}-{column}")
    for operation, variant in EXPECTED_STATUS
    if variant != "graph"
    for column in COLUMNS
]
CLOSED_CELLS = [
    pytest.param(operation, column, id=f"{operation}-{column}")
    for operation, variant in EXPECTED_STATUS
    if variant == "graph"
    for column in COLUMNS
]
CHAT_ROUTE = "create_chat_completion"
CHAT_CELLS = [
    pytest.param(variant, column, id=f"{variant}-{column}")
    for variant in MATRIX_REQUESTS[CHAT_ROUTE]
    for column in COLUMNS
]
V1_CELLS = [
    pytest.param(operation, column, id=f"{operation}-{column}")
    for operation in OPERATIONS
    for column in COLUMNS
]
RATE_LIMIT = 3
"""The in-process per-caller rate for the rate test; a stack keeps its own, 10 by default."""
BURST = 40
"""Requests per burst, over any limit the rate test meets."""
WINDOW_CLEARS = timedelta(seconds=5)
"""How long a full one-second rate window may take to let a caller through again."""
UNSAFE_SWEEP_TIMEOUT_SECONDS = 900
"""How long the unsafe-request test may take on a stack, which paces it and runs a model.

It sends 36 requests as each of 9 columns, 324 in all. The pacer holds the 180 search,
chat-completion, ingestion, failure and schedule requests 1.2 s apart, 216 s in all. The
other 144 go at 8 a second, under 20 s, and the two snapshots send about 22 reads. The 11
chat completions that answer 200 run the stack's model, each for at most the 30 s read
timeout, 330 s in all. The slowest run that can pass is under 600 s; the limit adds half
again.
"""
ADMIN_ROUTE = "/v1/admin/users"
METRICS_PATH = "/metrics"


def _first_request(operation: str) -> MatrixRequest:
    """Return the first matrix request of a route."""
    return next(iter(MATRIX_REQUESTS[operation].values()))


def _error_code(response: httpx.Response) -> object:
    """Return the code of a response's error envelope, or ``None`` when it has none."""
    if response.status_code < httpx.codes.BAD_REQUEST:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body["error"]["code"] if isinstance(body, dict) and "error" in body else None


def _fields(response: httpx.Response) -> list[object]:
    """Return the field each detail of a response's error envelope names."""
    details = envelope(response)["details"]
    return [detail["field"] for detail in details] if isinstance(details, list) else []


async def _check_cell(
    target: E2eTarget, cell: tuple[str, str], column: Column, response: httpx.Response
) -> None:
    """Check one cell's status, error code, envelope and body, naming its route and column.

    A 404 must equal the answer to the same request naming only unknown IDs. A success
    must come only from the sources the column reads, and from the one it named.
    """
    operation, variant = cell
    expected = expected_status(operation, variant, column, target.mode)
    where = f"{operation} ({variant}) as {column}"
    text = response.text
    if response.headers.get("content-type", "").startswith("application/json") and text:
        text = json.dumps(response.json(), ensure_ascii=False)
    leaked = document_markers(text, column=column)
    assert not leaked, f"{where} leaked {sorted(leaked)}"
    code = expected_code(operation, variant, expected)
    actual_code = _error_code(response)
    assert response.status_code == expected, (
        f"{where}: {response.status_code} ({actual_code}), expected {expected}"
    )
    if code is not None:
        assert actual_code == code, f"{where}: code {actual_code}, expected {code}"
    if expected == httpx.codes.UNAUTHORIZED:
        assert envelope(response) == UNAUTHENTICATED_ENVELOPE, where
    if expected == httpx.codes.NOT_FOUND:
        await _assert_answers_as_unknown(target, cell, column, response)
    if expected == httpx.codes.OK:
        if operation in CONTENT_ROUTES:
            assert_sources(cell, column, response.json())
        _assert_only_the_owner_lists_the_session(target, cell, column, response)


async def _assert_answers_as_unknown(
    target: E2eTarget, cell: tuple[str, str], column: Column, response: httpx.Response
) -> None:
    """Require a 404 to equal the 404 of the same request naming only unknown IDs.

    A use-case 404 that echoes the requested ID is compared with that ID put in place of
    the unknown one, so the message may name what was asked but nothing more.
    """
    request = MATRIX_REQUESTS[cell[0]][cell[1]]
    named, unknown = target.matrix_ids(column), target.unknown_ids(column)
    if request.filled(named) == request.filled(unknown):
        return
    twin = await target.send(column, request, ids=unknown)
    message = str(envelope(response)["message"])
    for name in sorted(named, key=lambda name: len(named[name]), reverse=True):
        message = message.replace(named[name], unknown[name])
    assert (twin.status_code, {**envelope(response), "message": message}) == (
        httpx.codes.NOT_FOUND,
        envelope(twin),
    ), f"{cell[0]} ({cell[1]}) as {column} answers unlike an unknown ID"


def _assert_only_the_owner_lists_the_session(
    target: E2eTarget, cell: tuple[str, str], column: Column, response: httpx.Response
) -> None:
    """Require hr.user's chat session in hr.user's session list, and in no other key's."""
    if cell[0] != "list_chat_sessions":
        return
    listed = {item["session_id"] for item in _items(response.json())}
    owner_sees_it = target.references.hr_session_id in listed
    assert owner_sees_it is (column is Column.HR), f"list_chat_sessions as {column}: {listed}"


def _items(body: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Return a page body's items."""
    items = body.get("items")
    return [item for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []


@pytest.mark.parametrize(("operation", "variant", "column"), MATRIX_CELLS)
async def test_leak_matrix(target: E2eTarget, operation: str, variant: str, column: Column) -> None:
    """One route, one target and one column answer the expected status and leak nothing.

    Each 404 also equals the answer to the same request naming unknown IDs, and each
    success comes only from the sources the key reads: from the one source a narrowed
    request names, and, for the picker, from exactly the project's sources the key reads.

    Mutants killed: an admin route reclassified as protected in the registry, which the
    static gate accepts and which answers readers 200; a named source outside the grants
    accepted, which answers hits the key must never find; evidence answered whatever its
    availability; the tenant a key names ignored; a 401 that tells a missing key from a
    wrong one; the conversation read's owner filter dropped, which shows hr.user's
    session to every key; a narrowing widened to the caller's whole scope; the picker
    without its coverage filter; a narrowing 404 that names the source it refused.
    """
    response = await target.send(column, MATRIX_REQUESTS[operation][variant])

    await _check_cell(target, (operation, variant), column, response)


@pytest.mark.parametrize("column", COLUMNS)
async def test_streamed_chat_respects_project_scope(target: E2eTarget, column: Column) -> None:
    """Detect foreign text or sources in any SSE event even when the final citations are correct."""
    cell = ("create_chat_completion", "in_scope")
    request = MATRIX_REQUESTS[cell[0]][cell[1]]
    assert isinstance(request.body, Mapping)
    response = await target.send(column, replace(request, body={**request.body, "stream": True}))
    if expected_status(*cell, column, target.mode) != httpx.codes.OK:
        await _check_cell(target, cell, column, response)
        return

    assert response.status_code == httpx.codes.OK
    assert response.headers["content-type"].startswith("text/event-stream")
    assert not document_markers(response.text, column=column)
    events = [
        line.removeprefix("event: ") for line in response.iter_lines() if line.startswith("event: ")
    ]
    data = [
        json.loads(line.removeprefix("data: "))
        for line in response.iter_lines()
        if line.startswith("data: ")
    ]
    started, preview, *_, completed = data
    assert list(dict.fromkeys(events)) == [
        "run.started",
        "retrieval.results",
        "message.delta",
        *(["citation"] if completed["citations"] else []),
        "usage",
        "run.completed",
    ]
    assert not document_markers(json.dumps(started))
    deltas = [
        payload["content"]
        for name, payload in zip(events, data, strict=True)
        if name == "message.delta"
    ]
    assert "".join(deltas) == completed["answer"]
    assert_sources(cell, column, preview)
    assert_sources(cell, column, completed)


@pytest.mark.parametrize(("variant", "column"), CHAT_CELLS)
async def test_chat_model_is_sent_only_text_the_caller_may_read(
    target: E2eTarget, variant: str, column: Column
) -> None:
    """The messages of a chat turn's model calls hold passages of the requested scope only.

    The model double answers the same text whatever it is sent, so no response shows what
    the prompt held. Each cell is sent as JSON and as a stream. An answered turn calls the
    model for its scope check and for its answer, with a passage of every source in scope,
    and a refused one never calls it. In process only: on a stack the model is a real one.

    Mutant killed: a passage outside the caller's access, or outside the project the
    request names, added to the prompt.
    """
    chat = in_process_stores(target).chat
    cell = (CHAT_ROUTE, variant)
    request = MATRIX_REQUESTS[CHAT_ROUTE][variant]
    assert isinstance(request.body, Mapping)
    answered = expected_status(*cell, column, target.mode) == httpx.codes.OK
    rule = expected_sources(*cell, column)
    in_scope = rule.allowed if answered and rule is not None else frozenset()

    for stream in (False, True):
        where = f"{CHAT_ROUTE} ({variant}, stream={stream}) as {column}"
        answers, checks = len(chat.requests), len(chat.gate_requests)
        await target.send(column, replace(request, body={**request.body, "stream": stream}))
        calls = [chat.requests[answers:], chat.gate_requests[checks:]]

        assert [bool(sent) for sent in calls] == [answered, answered], where
        messages = [message for sent in calls for call in sent for message in call.messages]
        text = "\n".join(str(message.content) for message in messages)
        leaked = document_markers(text, column=column)
        assert not leaked, f"{where} sent the model {sorted(leaked)}"
        assert text_sources(text) == in_scope, where


@pytest.mark.parametrize(("operation", "column"), CLOSED_CELLS)
async def test_closed_graph_search_answers_403_to_every_key(
    target: E2eTarget, operation: str, column: Column
) -> None:
    """A filter that needs graph search answers 403 ``graph_search_closed`` to every key.

    Graph search is the one closed surface left: there are no closed routes, so search
    and chat refuse such a filter per request, before any store is read.

    Mutant killed: the graph-facet clause dropped from the graph refusal, which runs the
    search and answers 200.
    """
    response = await target.send(column, MATRIX_REQUESTS[operation]["graph"])

    await _check_cell(target, (operation, "graph"), column, response)


@pytest.mark.parametrize(("operation", "column"), V1_CELLS)
async def test_authentication_precedes_invisible_tenant_validation(
    target: E2eTarget, operation: str, column: Column
) -> None:
    """Require 401 for missing or bad keys and 422 for an authenticated malformed tenant.

    This catches both validation before authentication and a missing character check.
    """
    response = await target.send(
        column, _first_request(operation), params={"tenant_id": INVISIBLE_TENANT}
    )

    assert not content_tokens(response.text)
    if column in {Column.NO_KEY, Column.BAD_KEY}:
        assert response.status_code == httpx.codes.UNAUTHORIZED
        assert envelope(response) == UNAUTHENTICATED_ENVELOPE
        return
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY, (
        f"{operation} as {column}: {response.status_code}"
    )
    error = envelope(response)
    assert (error["code"], error["message"]) == (
        "validation_error",
        TENANT_ID_CHARACTER_MESSAGE,
    )
    assert _fields(response) == ["tenant_id"]


@pytest.mark.parametrize("operation", sorted(OPERATIONS))
@pytest.mark.parametrize("column", [Column.NO_KEY, Column.BAD_KEY, Column.HR])
async def test_malformed_tenant_requires_a_valid_key(
    target: E2eTarget, operation: str, column: Column
) -> None:
    """Catch a dropped tenant length or NUL check and disclosure before authentication."""
    request = _first_request(operation)
    over_long = await target.send(
        column, replace(request, headers={**request.headers, "X-Tenant-Id": "T" * 129})
    )
    nul = await target.send(column, request, params={"tenant_id": f"{TENANT_A}\x00"})

    if column in {Column.NO_KEY, Column.BAD_KEY}:
        for response in (over_long, nul):
            assert response.status_code == httpx.codes.UNAUTHORIZED
            assert envelope(response) == UNAUTHENTICATED_ENVELOPE
        return
    assert (over_long.status_code, _fields(over_long)) == (422, ["X-Tenant-Id"])
    assert (nul.status_code, envelope(nul)["message"]) == (422, TENANT_ID_CHARACTER_MESSAGE)


@pytest.mark.parametrize(
    "operation", sorted(name for name in OPERATIONS if _first_request(name).body is not None)
)
async def test_malformed_json_is_refused_before_authentication(
    target: E2eTarget, operation: str
) -> None:
    """Pin FastAPI's JSON parsing order independently of tenant validation.

    A schedule create or patch answers 400 to a bad body, every other route 422.
    """
    request = _first_request(operation).filled(target.matrix_ids(Column.NO_KEY))
    response = await target.client(None).request(
        request.method,
        request.path,
        content=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    schedule_write = operation in {"create_schedule", "patch_schedule"}
    assert response.status_code == (400 if schedule_write else 422)
    assert envelope(response)["code"] == "validation_error"


@pytest.mark.timeout(UNSAFE_SWEEP_TIMEOUT_SECONDS)
async def test_unsafe_matrix_requests_change_nothing(target: E2eTarget) -> None:
    """Every matrix request that is not a GET, sent as every column, changes no record.

    The snapshot holds every kind of record such a request could touch: the audit log
    (every access change), the projects, connections, schedules and ingestion runs, the
    settings revision (its ETag), and each corpus key's chat sessions; in process also
    every table the canary reset writes. It is read through the tenant admin and each
    key, so a stack run checks the same records.

    Mutants killed: a matrix request that creates, changes or removes a record, which would
    make the matrix order-dependent and leave rows behind on a stack; a settings patch
    that saves a revision although it was sent as a dry run.
    """
    unsafe = [
        request
        for variants in MATRIX_REQUESTS.values()
        for request in variants.values()
        if request.method != "GET"
    ]
    before = await _state(target)

    statuses = [
        (await target.send(column, request)).status_code for column in COLUMNS for request in unsafe
    ]

    assert await _state(target) == before
    assert all(status < httpx.codes.INTERNAL_SERVER_ERROR for status in statuses), statuses


async def _state(target: E2eTarget) -> Mapping[str, object]:
    """Return every record a refused or safe request could change, as the target shows it."""
    admin = target.client(TENANT_A)
    settings = await admin.get("/v1/admin/settings")
    settings.raise_for_status()
    return {
        "audit rows": await target.audit_count(),
        "settings revision": settings.headers.get("etag"),
        **{
            collection: await list_items(admin, collection)
            for collection in ("projects", "connections", "schedules", "ingestions")
        },
        "chat sessions": {
            key_name: (await target.client(key_name).get("/v1/chat/sessions")).json()["items"]
            for key_name in KEY_NAMES
        },
        "reset tables": await _row_counts(target),
    }


async def _row_counts(target: E2eTarget) -> Mapping[str, int] | None:
    """Return every reset table's row count in process, or ``None`` on a stack."""
    if target.mode is E2eMode.STACK:
        return None
    return await in_process_stores(target).world.row_counts()


async def _statuses(client: httpx.AsyncClient, path: str, **headers: str) -> list[int]:
    """Send one concurrent burst so round-trip latency cannot pace the requests."""
    async with asyncio.TaskGroup() as group:
        requests = [group.create_task(client.get(path, headers=headers)) for _ in range(BURST)]
    return [request.result().status_code for request in requests]


def _answers_ok(client: httpx.AsyncClient) -> Callable[[], Awaitable[bool]]:
    """Return a check that ``GET /v1/me`` answers 200 for ``client``."""

    async def check() -> bool:
        """Tell whether ``GET /v1/me`` answers 200."""
        return (await client.get("/v1/me")).status_code == httpx.codes.OK

    return check


async def test_refusals_are_never_rate_limited(target: E2eTarget) -> None:
    """A refused request is never charged, even once the caller's own window is full.

    In process the per-caller rate is lowered to ``RATE_LIMIT`` for the test; a stack keeps
    its own, 10 a second by default. eng.user first fills its window with allowed
    requests until one answers 429, then gets only 403 on an admin route. nogroup.user
    and tenantb.user do the same with 404, and no key and a bad key get only 401.

    Mutant killed: the rate charged before the key check decides, which answers 429 to
    a refused request.
    """
    limited = (
        in_process_stores(target).rate_limited(RATE_LIMIT)
        if target.mode is E2eMode.IN_PROCESS
        else nullcontext()
    )
    with limited:
        refusals: dict[str, set[int]] = {}
        for key_name, path, headers in (
            ("eng.user", ADMIN_ROUTE, {}),
            ("nogroup.user", ADMIN_ROUTE, {}),
            ("tenantb.user", "/v1/me", {"X-Tenant-Id": TENANT_A}),
        ):
            client = target.burst_client(key_name)
            allowed = await _statuses(client, "/v1/me")
            assert httpx.codes.TOO_MANY_REQUESTS in allowed, f"{key_name} was never limited"
            refusals[key_name] = set(await _statuses(client, path, **headers))
        refusals["no-key"] = set(await _statuses(target.burst_client(None), "/v1/me"))
        bad = target.burst_client(None, raw_authorization=f"Bearer {target.wrong_secret_key()}")
        refusals["bad-key"] = set(await _statuses(bad, "/v1/me"))
    for key_name in ("eng.user", "nogroup.user", "tenantb.user"):
        await wait_for(
            _answers_ok(target.burst_client(key_name)),
            within=WINDOW_CLEARS,
            what=f"{key_name}'s rate window clearing",
        )

    assert refusals == {
        "eng.user": {403},
        "nogroup.user": {404},
        "tenantb.user": {404},
        "no-key": {401},
        "bad-key": {401},
    }


async def test_readyz_checks_the_stores_the_app_was_composed_with(
    target: E2eTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/readyz`` checks the database the app reads, not the one the environment names now.

    In process the app's control database is the live PostgreSQL, and the environment then
    names a closed port: the probe still reports PostgreSQL ok, as the admin routes do by
    reading it. The probe answers 503 there because Temporal is a closed port. On a stack
    every check answers ok.

    Mutant killed: the readiness checks built from a fresh read of the environment, which
    would report the closed port's failure.
    """
    admin = target.client("acl.admin")
    if target.mode is E2eMode.STACK:
        response = await target.client(None).get("/readyz")
        assert response.status_code == httpx.codes.OK
        assert set(response.json()["checks"].values()) == {"ok"}
        return
    app = in_process_stores(target).app
    with closed_port() as port:
        monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", f"postgresql+asyncpg://127.0.0.1:{port}/x")
        _forget_readiness(app)
        try:
            ready = await target.client(None).get("/readyz")
            projects = await admin.get("/v1/admin/projects")
        finally:
            _forget_readiness(app)

    assert ready.status_code == httpx.codes.SERVICE_UNAVAILABLE
    assert ready.json()["checks"]["postgres"] == "ok"
    assert ready.json()["checks"]["temporal"] == "fail"
    assert projects.status_code == httpx.codes.OK


def _forget_readiness(app: FastAPI) -> None:
    """Drop the app's readiness checks, so the next ``/readyz`` builds them again."""
    if hasattr(app.state, "readiness"):
        del app.state.readiness


async def test_metrics_is_served_outside_the_route_registry(target: E2eTarget) -> None:
    """``/metrics`` is no registry route and answers only the scrape token on the ops port.

    The public port answers 404 to every column, and no API key reads it. In process the
    ops port is the app's own and its scrape token is the session's; on a stack only the
    public port is checked. Neither the registry, the routes the key check walks nor the
    API schema holds the path.

    Mutants killed: ``/metrics`` served on the public port; the ops port accepting an API
    key in place of the scrape token.
    """
    schema = (await target.client(None).get("/openapi.json")).json()
    public = {
        column: (await target.column_client(column).get(METRICS_PATH)).status_code
        for column in COLUMNS
    }

    assert METRICS_PATH not in schema["paths"]
    assert METRICS_PATH not in PUBLIC_ROUTE_PATHS.values()
    assert set(public.values()) == {404}
    if target.mode is E2eMode.STACK:
        return
    stores = in_process_stores(target)
    assert METRICS_PATH not in {route.path for route in api_routes(stores.app.routes)}
    ops = f"http://testserver:{OPS_PORT}{METRICS_PATH}"
    refused = {
        name: (await target.client(name).get(ops)).status_code for name in (*target.keys, None)
    }
    scraped = await target.client(None, raw_authorization=f"Bearer {METRICS_SCRAPE_TOKEN}").get(ops)
    assert set(refused.values()) == {401}
    assert scraped.status_code == httpx.codes.OK
    assert content_tokens(scraped.text) == frozenset()
    assert not any(raw in scraped.text for raw in target.keys.values())
