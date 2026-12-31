"""One access decision record per HTTP request that reaches its key check.

A public route runs no key check and leaves no record. Neither does a protected request
that fails validation before its key is checked. The app runs in the test's own event loop
over the canary search world, with a recording access telemetry on its state, so every
record a request emits is visible. Each security test names the mutant it kills.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from app_test_access import (
    KEY_ENVIRONMENT,
    FakeMonotonic,
    RecordingAccessTelemetry,
    bearer,
    canary_admin,
    canary_client,
)
from app_test_fixtures import MockAppService
from httpx import AsyncClient, Response
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.metrics import ApiMetricsMiddleware
from harborrag_app.api.middleware import AccessDecisionMiddleware
from harborrag_app.api.settings import ApiSettings
from harborrag_core.base import utc_now
from harborrag_core.models.errors import HarborChatConnectionError
from harborrag_core.security.canary_corpus import PROJECT_A, TENANT_A, canary_source_id
from harborrag_core.security.grants import CallerKind
from harborrag_engine.security import (
    AccessDecision,
    AccessService,
    AccessServiceOptions,
    DecisionRecord,
    DropReason,
    Transport,
)
from harborrag_runtime.observability.access_telemetry import RuntimeAccessTelemetry
from harborrag_runtime.testing.acl_world import (
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_search_world,
)

pytestmark = [
    pytest.mark.graybox,
    pytest.mark.acl,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

SEARCH_PATH = "/v1/search"
CHAT_PATH = "/v1/chat/completions"
GRANTS_PATH = "/v1/admin/grants"
SEARCH_OPERATION = "search"
CHAT_OPERATION = "create_chat_completion"
GRANT_OPERATION = "create_grant"
UNAUTHENTICATED_FRAME = (
    "error",
    {"code": "unauthenticated", "message": "missing or invalid credentials"},
)
"""The last frame of a stream whose key stopped passing its check."""
PUBLIC_PATHS = ("/healthz", "/readyz", "/openapi.json")
"""The probes and the API schema, which run no key check."""

Send = Callable[[AsyncClient, CanarySearchWorld, MockAppService], Awaitable[Response]]


@pytest_asyncio.fixture
async def world() -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on an embedded Qdrant."""
    async with canary_search_world() as opened:
        yield opened


@pytest.fixture
def service() -> MockAppService:
    """Return the app service the client serves, whose fake chat model answers every turn."""
    return MockAppService()


@pytest.fixture
def recording() -> RecordingAccessTelemetry:
    """Return the access telemetry the app sends each decision to."""
    return RecordingAccessTelemetry()


@pytest_asyncio.fixture
async def client(
    world: CanarySearchWorld, service: MockAppService, recording: RecordingAccessTelemetry
) -> AsyncIterator[AsyncClient]:
    """Yield a client of the app started over ``world``, recording into ``recording``."""
    async with canary_client(
        world, service, admin=canary_admin(world), telemetry=recording
    ) as opened:
        yield opened


async def _post(
    client: AsyncClient, world: CanarySearchWorld, key_name: str, path: str, body: object
) -> Response:
    """Send ``body`` to ``path`` with the corpus key ``key_name``."""
    return await client.post(path, json=body, headers=bearer(world.keys[key_name]))


async def _allowed_search(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> Response:
    """Search as hr.user for a canary its grants reach."""
    del service
    return await _post(client, world, "hr.user", SEARCH_PATH, {"query": "CANARY-EMPLOYEES"})


async def _search_narrowed_outside_grants(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> Response:
    """Search as eng.user, narrowed to the EMPLOYEES source its grants miss."""
    del service
    body = {"query": "q", "source_ids": [str(canary_source_id("employees"))]}
    return await _post(client, world, "eng.user", SEARCH_PATH, body)


async def _grant_by_a_reader(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> Response:
    """Ask, as the reader eng.user, for a reader grant to its own group."""
    del service
    body = {"group_id": str(world.store.group_id("Engineering")), "role": "reader"}
    return await _post(client, world, "eng.user", GRANTS_PATH, body)


async def _search_with_the_store_down(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> Response:
    """Search as hr.user, whose key is cached, after the permission store went down."""
    del service
    await world.caller("hr.user")
    world.store.fail = True
    return await _post(client, world, "hr.user", SEARCH_PATH, {"query": "CANARY-RECRUITING"})


async def _chat_with_the_model_down(
    client: AsyncClient, world: CanarySearchWorld, service: MockAppService
) -> Response:
    """Ask hr.user's question while the chat model cannot be reached."""
    service.chat.failure = HarborChatConnectionError("provider unreachable")
    body = {"message": "CANARY-EMPLOYEES", "mode": "instant"}
    return await _post(client, world, "hr.user", CHAT_PATH, body)


@dataclass(frozen=True)
class _Protected:
    """One protected request and the record it must leave.

    Attributes:
        send: Sends the request.
        key_name: The corpus key it presents.
        status: The status it answers with.
        decision: The decision its record holds.
        operation: The operation its record names.
        fields: Other record fields and the value each must hold.
        least_kept: The fewest candidates the final check may have kept.
    """

    send: Send
    key_name: str
    status: int
    decision: AccessDecision
    operation: str
    fields: Mapping[str, object] = field(default_factory=dict)
    least_kept: int = 0


REFUSED_BEFORE_SEARCH: Mapping[str, object] = {
    "tenant_id": TENANT_A,
    "candidates_before_count": 0,
    "candidates_after_count": 0,
    "dropped": {},
}
"""A search its narrowed check refused keeps the key check's own tenant and searched nothing."""
PROTECTED_REQUESTS = {
    "allowed": _Protected(
        _allowed_search,
        "hr.user",
        200,
        AccessDecision.ALLOWED,
        SEARCH_OPERATION,
        {"caller_kind": CallerKind.USER, "tenant_id": TENANT_A, "grants_count": 3},
        least_kept=1,
    ),
    "not_found": _Protected(
        _search_narrowed_outside_grants,
        "eng.user",
        404,
        AccessDecision.NOT_FOUND,
        SEARCH_OPERATION,
        REFUSED_BEFORE_SEARCH,
    ),
    "forbidden": _Protected(
        _grant_by_a_reader, "eng.user", 403, AccessDecision.FORBIDDEN, GRANT_OPERATION
    ),
    "unavailable": _Protected(
        _search_with_the_store_down,
        "hr.user",
        503,
        AccessDecision.UNAVAILABLE,
        SEARCH_OPERATION,
    ),
    "backend_unavailable": _Protected(
        _chat_with_the_model_down,
        "hr.user",
        503,
        AccessDecision.ALLOWED,
        CHAT_OPERATION,
        {"tenant_id": TENANT_A},
    ),
}
"""Protected requests, by the decision they end in. The last is a 503 that is no refusal."""


def _only_record(recording: RecordingAccessTelemetry) -> DecisionRecord:
    """Return the one record the request left, failing when it left none or several."""
    assert len(recording.records) == 1, recording.records
    return recording.records[0]


def _frames(body: str) -> list[tuple[str, dict[str, Any]]]:
    """Return the event name and data of each frame of an event stream, without pings."""
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        lines = [line for line in block.splitlines() if not line.startswith(":")]
        if not lines:
            continue
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
        data = next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
        frames.append((event, json.loads(data)))
    return frames


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(PROTECTED_REQUESTS.values()), ids=list(PROTECTED_REQUESTS))
async def test_each_protected_request_leaves_exactly_one_record(
    client: AsyncClient,
    world: CanarySearchWorld,
    service: MockAppService,
    recording: RecordingAccessTelemetry,
    case: _Protected,
) -> None:
    """A protected request leaves one record of its key, operation and decision.

    A chat whose model is down answers 503 and stays ``allowed``, because the access check
    passed and only an access error is a refusal. A search refused by its narrowed check
    keeps the caller's own tenant, which the route's key check reached first.

    Mutants killed: the decision taken from the status code, which records the model
    outage as ``unavailable``; ``note_refusal`` left out of the error handler, which records
    every refusal as ``allowed``; the operation never named, which leaves no record; a
    nested open that misses the request's scope, which leaves a second record.
    """
    response = await case.send(client, world, service)

    assert response.status_code == case.status, response.text
    record = _only_record(recording)
    assert record.transport is Transport.HTTP
    assert record.operation == case.operation
    assert record.decision is case.decision
    assert record.key_id == world.store.key_id(case.key_name)
    assert {name: getattr(record, name) for name in case.fields} == case.fields
    assert record.candidates_after_count >= case.least_kept


@pytest.mark.asyncio
async def test_a_request_over_its_rate_limit_is_an_allowed_record(
    world: CanarySearchWorld, recording: RecordingAccessTelemetry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid key's request refused with 429 leaves one ``allowed`` record, as the others do.

    The limit is charged to a caller whose key check already passed.

    Mutants killed: a refusal for rate recorded as an access refusal, or not at all.
    """
    monkeypatch.setenv("HARBORRAG_HTTP_RATE_DEFAULT", "1")
    async with canary_client(world, admin=canary_admin(world), telemetry=recording) as limited:
        headers = bearer(world.keys["hr.user"])
        responses = await asyncio.gather(
            *(limited.get("/v1/me", headers=headers) for _ in range(5))
        )

    assert {response.status_code for response in responses} == {200, 429}
    assert [record.decision for record in recording.records] == [AccessDecision.ALLOWED] * 5
    assert {record.key_id for record in recording.records} == {world.store.key_id("hr.user")}


@pytest.mark.asyncio
async def test_missing_key_is_one_unauthenticated_record_without_a_key_id(
    client: AsyncClient, recording: RecordingAccessTelemetry
) -> None:
    """A request without a key is one ``unauthenticated`` record that names no key.

    Mutant killed: ``name_operation`` placed after the key check, which leaves 401s
    unrecorded.
    """
    response = await client.get("/v1/me")

    assert response.status_code == 401
    record = _only_record(recording)
    assert record.operation == "me"
    assert record.decision is AccessDecision.UNAUTHENTICATED
    assert record.key_id is None


@pytest.mark.asyncio
async def test_a_bad_tenant_from_a_valid_key_is_not_recorded_as_an_outage(
    client: AsyncClient, world: CanarySearchWorld, recording: RecordingAccessTelemetry
) -> None:
    """A verified key whose request names two tenants leaves a record of that key.

    Mutant killed: the caller noted only by the access check, which the 422 comes before, so
    any client raises the outage series while the permission store is healthy.
    """
    response = await client.get(
        "/v1/me",
        params={"tenant_id": "tenant-b"},
        headers={**bearer(world.keys["hr.user"]), "X-Tenant-Id": "tenant-a"},
    )

    assert response.status_code == 422, response.text
    record = _only_record(recording)
    assert record.decision is AccessDecision.INVALID_REQUEST
    assert record.key_id == world.store.key_id("hr.user")
    assert record.tenant_id is None


@pytest.mark.asyncio
async def test_a_chat_connection_outside_the_grants_is_an_access_refusal(
    client: AsyncClient, world: CanarySearchWorld, recording: RecordingAccessTelemetry
) -> None:
    """eng.user may read part of the project, but not the source of the connection it names.

    Kills: the connection's own narrowing check, which runs after the project's, recorded
    as ``allowed``.
    """
    body = {"message": "q", "mode": "instant", "connections": [f"{PROJECT_A}/employees"]}

    response = await _post(client, world, "eng.user", CHAT_PATH, body)

    assert response.status_code == 404, response.text
    record = _only_record(recording)
    assert record.decision is AccessDecision.NOT_FOUND
    assert record.key_id == world.store.key_id("eng.user")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "status", "decision"),
    [
        ({"message": "q", "session_id": "ses_unknown"}, 404, AccessDecision.ALLOWED),
        ({"message": ""}, 422, AccessDecision.INVALID_REQUEST),
        (
            {"message": "q", "filters": {"or": [{"field": "source", "op": "eq", "value": "x"}]}},
            422,
            AccessDecision.INVALID_REQUEST,
        ),
    ],
    ids=["unknown_session", "bad_body", "unsupported_filter"],
)
async def test_a_wrong_id_or_argument_is_no_access_refusal(  # noqa: PLR0913 - fixtures and case
    client: AsyncClient,
    world: CanarySearchWorld,
    recording: RecordingAccessTelemetry,
    body: dict[str, Any],
    status: int,
    decision: AccessDecision,
) -> None:
    """A chat the access check let through is never recorded as an access ``not_found``.

    Kills: an unknown session ID counted as a refusal, and a request refused for its body
    counted as ``allowed``.
    """
    response = await _post(client, world, "hr.user", CHAT_PATH, body)

    assert response.status_code == status, response.text
    record = _only_record(recording)
    assert record.decision is decision
    assert record.key_id == world.store.key_id("hr.user")


@pytest.mark.asyncio
async def test_public_routes_leave_no_record(
    client: AsyncClient, recording: RecordingAccessTelemetry
) -> None:
    """The probes and the API schema run no key check, so they leave no record.

    The readiness probe answers 200 or 503, as the test app's own dependency checks decide.
    It is served either way.

    Mutant killed: the middleware emitting a record for every request, so public probes
    inflate the decision counts.
    """
    healthz, readyz, schema = [(await client.get(path)).status_code for path in PUBLIC_PATHS]

    assert (healthz, schema) == (200, 200)
    assert readyz in {200, 503}
    assert recording.records == []


@pytest.mark.asyncio
async def test_streamed_chat_emits_exactly_one_record(
    client: AsyncClient, world: CanarySearchWorld, recording: RecordingAccessTelemetry
) -> None:
    """A streamed answer leaves one record, with the drop its retrieval made.

    Chat finishes its answer before the stream starts, so the drop is noted while the scope
    is open even when the scope closes before the body runs. This test therefore kills no
    mutant of its own. The revoked-key stream test below kills the early-closing scope.
    """
    body = {"message": STALE_EMPLOYEES_TOKEN, "mode": "instant", "stream": True}

    response = await _post(client, world, "hr.user", CHAT_PATH, body)

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    record = _only_record(recording)
    assert record.operation == CHAT_OPERATION
    assert record.decision is AccessDecision.ALLOWED
    assert record.dropped == {DropReason.NOT_ACTIVE: 1}


@pytest.mark.asyncio
async def test_a_key_revoked_while_its_stream_runs_is_one_unauthenticated_record(
    world: CanarySearchWorld, service: MockAppService, recording: RecordingAccessTelemetry
) -> None:
    """A stream that ends with the key check's error frame is recorded as that refusal.

    The key check's cache lives one microsecond, which is also the stream's re-check
    interval, so the stream re-runs the check before its first frame. The cache's clock
    moves only when the test advances it, right after it revokes the key mid-answer.

    Mutants killed: the scope closed before the body iterator ran, as a
    ``BaseHTTPMiddleware`` does, which loses the refusal and records ``allowed``; the
    stream's refusal turned into an error frame without ``note_refusal``.
    """
    monotonic = FakeMonotonic()
    guard = AccessService(
        world.store,
        AccessServiceOptions(environment=KEY_ENVIRONMENT, cache_ttl=timedelta(microseconds=1)),
        monotonic=monotonic,
    )
    service.chat.hold = asyncio.Event()
    body = {"message": "CANARY-EMPLOYEES", "mode": "instant", "stream": True}

    guarded = replace(world, access=guard)
    async with canary_client(
        guarded, service, admin=canary_admin(guarded), telemetry=recording
    ) as client:
        sent = asyncio.create_task(_post(client, world, "hr.user", CHAT_PATH, body))
        await service.chat.answering.wait()
        world.store.revoke_key("hr.user", utc_now())
        monotonic.advance(1)
        service.chat.hold.set()
        response = await sent

    assert response.status_code == 200, response.text
    assert _frames(response.text)[-1] == UNAUTHENTICATED_FRAME
    record = _only_record(recording)
    assert record.operation == CHAT_OPERATION
    assert record.decision is AccessDecision.UNAUTHENTICATED
    assert record.key_id == world.store.key_id("hr.user")


def test_access_middleware_runs_inside_the_server_span() -> None:
    """The access middleware runs inside the metrics middleware's server span.

    ``user_middleware`` lists the outermost first. The global tracer cannot be swapped in
    process, so this order stands in for a span assertion.

    Mutant killed: the middleware added outside the span, so the key ID lands on no span.
    """
    app = create_fastapi_app(ApiSettings())

    order = [middleware.cls for middleware in app.user_middleware]

    assert order.index(ApiMetricsMiddleware) < order.index(AccessDecisionMiddleware)


@pytest.mark.asyncio
async def test_decision_metrics_for_the_four_requests(
    world: CanarySearchWorld, service: MockAppService
) -> None:
    """Four protected requests give one decision point each, and lookup timings.

    The key check's access service and the app share one runtime access telemetry over a
    test meter, as production composition wires them.
    """
    reader = InMemoryMetricReader()
    telemetry = RuntimeAccessTelemetry(meter=MeterProvider(metric_readers=[reader]).get_meter("t"))
    guard = AccessService(
        world.store, AccessServiceOptions(environment=KEY_ENVIRONMENT), telemetry=telemetry
    )
    guarded = replace(world, access=guard)
    four = ("allowed", "not_found", "forbidden", "unavailable")

    async with canary_client(
        guarded, service, admin=canary_admin(guarded), telemetry=telemetry
    ) as client:
        statuses = [
            (await PROTECTED_REQUESTS[name].send(client, guarded, service)).status_code
            for name in four
        ]

    assert statuses == [200, 404, 403, 503]
    decisions = _points(reader, "harborrag.access.decisions")
    assert {labels: point.value for labels, point in decisions.items()} == {
        (
            ("decision", name),
            ("operation", PROTECTED_REQUESTS[name].operation),
            ("transport", "http"),
        ): 1
        for name in four
    }
    lookups = _points(reader, "harborrag.access.context.duration")
    assert set(lookups) == {(("cache", "hit"),), (("cache", "miss"),)}


def _points(reader: InMemoryMetricReader, name: str) -> dict[tuple[tuple[str, Any], ...], Any]:
    """Return the data points of one instrument, keyed by their sorted attributes."""
    data = reader.get_metrics_data()
    assert data is not None
    return {
        tuple(sorted(dict(point.attributes or {}).items())): point
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == name
        for point in metric.data.data_points
    }
