"""``GET /v1/admin/ingestions`` and ``/{ingestion_id}`` read runs as ``Ingestion`` under editor."""

from __future__ import annotations

import base64
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from test_api_admin_connections import _BODY, _PATH

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import (
    DEFAULT_ACTOR_TYPE,
    IngestionTask,
    IngestionTaskState,
    TaskPage,
    TaskTrigger,
)
from harborrag_engine.control_plane.connection_views import IngestionLinks
from harborrag_engine.ingestion.operations import IngestionOperations
from harborrag_runtime.application.ingestion.service import IngestionApplicationService
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.ingestion_contracts import IngestionGateway
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = pytest.mark.unit

_LIST = "/v1/admin/ingestions"
_KEYS = {
    "ingestion_id",
    "tenant_id",
    "project_id",
    "connection_id",
    "mode",
    "status",
    "counters",
    "stages",
    "error_category",
    "error_message",
    "triggered_by",
    "settings_revision",
    "connection_revision",
    "workflow_id",
    "run_id",
    "trace_id",
    "links",
    "created_at",
    "finished_at",
}
_T0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


class _Runs:
    """In-memory run registry with the listing filters of the real one."""

    def __init__(self) -> None:
        self.tasks: list[IngestionTask] = []
        self.failure_stages: dict[str, dict[str, int]] = {}

    def add(
        self, task_id: str, *, tenant: str, source_key: str, status: IngestionTaskState, age: int
    ) -> None:
        self.tasks.append(
            IngestionTask(
                task_id=task_id,
                source_scope_id=f"scope-{source_key}",
                status=status,
                request={"tenant_id": tenant, "connection_id": source_key},
                submitted_at=_T0 + timedelta(minutes=age),
            )
        )

    def started_by(self, task_id: str, *, actor_type: str, actor: str) -> None:
        """Record who started ``task_id`` the way the task registry does."""
        self.tasks = [
            task.model_copy(
                update={"request": {**task.request, "actor_type": actor_type, "actor": actor}}
            )
            if task.task_id == task_id
            else task
            for task in self.tasks
        ]

    def failed_as(self, task_id: str, *, error_code: str, detail: str | None = None) -> None:
        """Record ``task_id``'s failure summary the way ``sources.fail`` does."""
        summary = {"error_code": error_code, **({"error_detail": detail} if detail else {})}
        self.tasks = [
            task.model_copy(update={"summary": summary}) if task.task_id == task_id else task
            for task in self.tasks
        ]

    async def source_keys(self, *, tenant_id: str) -> frozenset[str]:
        return frozenset(
            str(task.request["connection_id"])
            for task in self.tasks
            if task.request["tenant_id"] == tenant_id
        )

    async def get(self, task_id: str) -> IngestionTask | None:
        return next((task for task in self.tasks if task.task_id == task_id), None)

    async def progress(self, task_id: str) -> dict[str, int]:
        failed = sum(self.failure_stages.get(task_id, {}).values())
        return {"published": 1} | ({"failed": failed} if failed else {})

    async def progress_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        return {task_id: await self.progress(task_id) for task_id in task_ids}

    async def failure_stages_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        return {
            task_id: self.failure_stages[task_id]
            for task_id in task_ids
            if task_id in self.failure_stages
        }

    async def list_tasks(  # noqa: PLR0913 - mirrors the registry
        self,
        *,
        tenant_ids: frozenset[str] | None = None,
        statuses: Sequence[str] | None = None,
        before_submitted_at: datetime | None = None,
        before_task_id: str | None = None,
        scope_connection_ids: frozenset[str] | None = None,
        created_after: datetime | None = None,
        trigger: TaskTrigger | None = None,
        limit: int = 50,
    ) -> TaskPage:
        found = sorted(
            (
                task
                for task in self.tasks
                if (tenant_ids is None or task.request["tenant_id"] in tenant_ids)
                and (statuses is None or task.status.value in statuses)
                and (
                    scope_connection_ids is None
                    or task.request["connection_id"] in scope_connection_ids
                )
                and (created_after is None or task.submitted_at >= created_after)
                and (before_submitted_at is None or task.submitted_at < before_submitted_at)
                and (trigger is None or _started(task, trigger))
            ),
            key=lambda task: task.submitted_at,
            reverse=True,
        )
        return TaskPage(tuple(found[:limit]), has_more=len(found) > limit)


def _started(task: IngestionTask, trigger: TaskTrigger) -> bool:
    """Whether ``trigger`` started ``task``; a run that records no actor type is a user's."""
    actor_type = task.request.get("actor_type") or DEFAULT_ACTOR_TYPE
    return actor_type == trigger.actor_type and trigger.actor in (None, task.request.get("actor"))


class _App(MockAppService):
    def __init__(self, world: ConnectionWorld, runs: _Runs) -> None:
        super().__init__()
        self.world = world
        self.connection_service = world.service
        self.ingestion_operations = IngestionOperations(
            connections=lambda: world.control_plane.connections,
            runs=_provide(runs),
            links=IngestionLinks(None, "default", None),
            actions=world.submitter,  # type: ignore[arg-type]
        )


def _provide(runs: _Runs):  # type: ignore[no-untyped-def]
    async def provider() -> _Runs:
        return runs

    return provider


@pytest.fixture
def runs() -> _Runs:
    """An empty in-memory store of ingestion runs."""
    return _Runs()


@pytest.fixture
def world() -> ConnectionWorld:
    """A connection world holding one demo project of tenant acme."""
    return connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, runs: _Runs, world: ConnectionWorld, access: AccessFixture
) -> Iterator[TestClient]:
    """A test client signed in as the acme ingestor, with the demo connections created first."""
    app_service = _App(world, runs)
    monkeypatch.setattr(api_app, "select_app_service", lambda: (app_service, "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app) as test_client:
        test_client.headers.update(access.headers("acme.ingestor"))
        test_client.headers["X-Tenant-Id"] = "acme"
        assert test_client.put(_PATH, json=_BODY).status_code == 201
        wiki = "/v1/admin/projects/demo/connections/demo-wiki"
        assert test_client.put(wiki, json=_BODY).status_code == 201
        keys = {
            c.connection_id: c.source_key
            for c in world.control_plane.connections.connections.values()
        }
        done, failed = IngestionTaskState.COMPLETED, IngestionTaskState.FAILED
        runs.add("ing_old", tenant="acme", source_key=keys["demo-tickets"], status=done, age=0)
        runs.add("ing_bad", tenant="acme", source_key=keys["demo-tickets"], status=failed, age=1)
        runs.add("ing_wiki", tenant="acme", source_key=keys["demo-wiki"], status=done, age=2)
        runs.add("ing_other", tenant="globex", source_key="x/y", status=done, age=3)
        yield test_client


def _ids(response) -> list[str]:  # type: ignore[no-untyped-def]
    return [item["ingestion_id"] for item in response.json()["items"]]


def test_list_returns_the_ingestion_shape_newest_first_for_the_tenant(client: TestClient) -> None:
    """The list returns the tenant's runs newest first, with no cursor when all fit."""
    response = client.get(_LIST)

    assert response.status_code == 200
    assert _ids(response) == ["ing_wiki", "ing_bad", "ing_old"]
    assert set(response.json()["items"][0]) == _KEYS
    assert response.json()["items"][0]["connection_id"] == "demo-wiki"
    assert response.json()["next_cursor"] is None


def test_get_reconciles_pause_and_unpause_made_outside_the_api(
    client: TestClient, runs: _Runs, world: ConnectionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = AsyncMock(spec=IngestionGateway)
    gateway.execution_status.return_value = "running"

    async def provide_gateway() -> IngestionGateway:
        return gateway

    service = IngestionApplicationService(
        RuntimeSettings(),
        client_provider=provide_gateway,
        task_store_provider=_provide(runs),
        source_input_builder=AsyncMock(),
    )
    monkeypatch.setattr(world.submitter, "reconcile_task", service.reconcile_task)
    runs.add(
        "ing_active",
        tenant="acme",
        source_key=str(runs.tasks[0].request["connection_id"]),
        status=IngestionTaskState.RUNNING,
        age=4,
    )
    path = f"{_LIST}/ing_active"
    assert client.get(path).json()["status"] == "running"

    gateway.execution_status.return_value = "paused"
    response = client.get(path)

    assert response.status_code == 200
    assert set(response.json()) == _KEYS
    assert response.json()["status"] == "paused"
    assert response.json()["finished_at"] is None

    gateway.execution_status.return_value = "running"
    assert client.get(path).json()["status"] == "running"
    gateway.pause.assert_not_awaited()
    gateway.resume.assert_not_awaited()


def test_stages_carry_each_run_s_failure_steps(client: TestClient, runs: _Runs) -> None:
    """A run's stages count documents done and failed, with failures at their own step."""
    runs.failure_stages["ing_bad"] = {"EncodeChunks": 2}
    expected = [
        {"stage": "capture", "done": 3, "failed": 0, "total": 3},
        {"stage": "interpret", "done": 3, "failed": 0, "total": 3},
        {"stage": "commit", "done": 3, "failed": 0, "total": 3},
        {"stage": "derive", "done": 1, "failed": 2, "total": 3},
        {"stage": "publish", "done": 1, "failed": 0, "total": 3},
    ]

    listed = {item["ingestion_id"]: item for item in client.get(_LIST).json()["items"]}
    one = client.get(f"{_LIST}/ing_bad").json()

    # One published document plus the two failures at EncodeChunks.
    assert listed["ing_bad"]["stages"] == expected
    assert one["stages"] == expected
    assert [entry["failed"] for entry in listed["ing_old"]["stages"]] == [0, 0, 0, 0, 0]


def test_status_filter_keeps_one_status(client: TestClient) -> None:
    """The status filter keeps only runs in that status."""
    assert _ids(client.get(_LIST, params={"status": "failed"})) == ["ing_bad"]


def test_status_outside_the_spec_enum_is_a_422_on_status(client: TestClient) -> None:
    """A status outside the spec enum answers 422 on the status field."""
    response = client.get(_LIST, params={"status": "done"})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "status"


def test_connection_ref_and_project_filters(client: TestClient) -> None:
    """The connection_ref and project_id filters keep matching runs and none for unknown ones."""
    assert _ids(client.get(_LIST, params={"connection_ref": "demo/demo-tickets"})) == [
        "ing_bad",
        "ing_old",
    ]
    assert _ids(client.get(_LIST, params={"project_id": "demo"})) == [
        "ing_wiki",
        "ing_bad",
        "ing_old",
    ]
    assert _ids(client.get(_LIST, params={"connection_ref": "demo/missing"})) == []
    assert _ids(client.get(_LIST, params={"project_id": "nope"})) == []


def test_a_deleted_connections_runs_stay_listed_under_its_ref_and_project(
    client: TestClient, world: ConnectionWorld
) -> None:
    """After a connection is deleted its runs are still listed under its ref and project."""
    stored = world.control_plane.connections.connections
    for pk in [pk for pk, row in stored.items() if row.connection_id == "demo-tickets"]:
        del stored[pk]

    by_ref = client.get(_LIST, params={"connection_ref": "demo/demo-tickets"})

    assert _ids(by_ref) == ["ing_bad", "ing_old"]
    assert {(item["project_id"], item["connection_id"]) for item in by_ref.json()["items"]} == {
        ("demo", "demo-tickets")
    }
    assert _ids(client.get(_LIST, params={"project_id": "demo"})) == [
        "ing_wiki",
        "ing_bad",
        "ing_old",
    ]
    assert _ids(client.get(_LIST, params={"project_id": "nope"})) == []


@pytest.fixture
def started(runs: _Runs) -> _Runs:
    """The runs, with ``ing_wiki`` started by an API key and ``ing_bad`` by a schedule."""
    runs.started_by("ing_wiki", actor_type="api_key", actor="key_1")
    runs.started_by("ing_bad", actor_type="schedule", actor="tickets-hourly")
    return runs


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"trigger": "user"}, ["ing_old"]),
        ({"trigger": "api_key"}, ["ing_wiki"]),
        ({"trigger": "schedule"}, ["ing_bad"]),
        ({"schedule_id": "tickets-hourly"}, ["ing_bad"]),
        ({"trigger": "schedule", "schedule_id": "tickets-hourly"}, ["ing_bad"]),
        ({"schedule_id": "wiki-nightly"}, []),
        ({"trigger": "user", "schedule_id": "tickets-hourly"}, []),
    ],
)
def test_trigger_and_schedule_filters_keep_the_runs_that_starter_began(
    client: TestClient, started: _Runs, params: dict[str, str], expected: list[str]
) -> None:
    """The trigger and schedule filters keep the runs the given starter began."""
    response = client.get(_LIST, params=params)

    assert response.status_code == 200
    assert _ids(response) == expected


def test_a_run_a_schedule_started_names_the_schedule(client: TestClient, started: _Runs) -> None:
    """A run started by a schedule names that schedule as the principal that triggered it."""
    (item,) = client.get(_LIST, params={"schedule_id": "tickets-hourly"}).json()["items"]

    assert item["triggered_by"] == {"principal_type": "schedule", "principal_id": "tickets-hourly"}


def test_trigger_outside_the_spec_enum_is_a_422_on_trigger(client: TestClient) -> None:
    """A trigger outside the spec enum answers 422 on the trigger field."""
    response = client.get(_LIST, params={"trigger": "robot"})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "trigger"


@pytest.mark.parametrize("other", [{"trigger": "api_key"}, {"schedule_id": "tickets-hourly"}])
def test_cursor_is_bound_to_its_trigger_and_schedule_filters(
    client: TestClient, other: dict[str, str]
) -> None:
    """A cursor answers 422 on cursor when the trigger or schedule filter changes."""
    first = client.get(_LIST, params={"limit": 2, "trigger": "user"})
    cursor = first.json()["next_cursor"]

    second = client.get(_LIST, params={"limit": 2, "trigger": "user", "cursor": cursor})
    moved = client.get(_LIST, params={"limit": 2, "cursor": cursor, **other})

    assert _ids(first) == ["ing_wiki", "ing_bad"]
    assert _ids(second) == ["ing_old"]
    assert moved.status_code == 422
    assert moved.json()["error"]["details"][0]["field"] == "cursor"


def test_created_after_cuts_older_runs(client: TestClient) -> None:
    """The created_after filter drops runs created before the cutoff."""
    cutoff = (_T0 + timedelta(minutes=1)).isoformat()

    assert _ids(client.get(_LIST, params={"created_after": cutoff})) == ["ing_wiki", "ing_bad"]


def test_cursor_walks_pages_and_is_bound_to_its_filters(client: TestClient) -> None:
    """The cursor pages the runs and answers 422 on cursor when the status filter changes."""
    first = client.get(_LIST, params={"limit": 2})
    cursor = first.json()["next_cursor"]
    second = client.get(_LIST, params={"limit": 2, "cursor": cursor})
    other_filter = client.get(_LIST, params={"limit": 2, "cursor": cursor, "status": "failed"})

    assert _ids(first) == ["ing_wiki", "ing_bad"]
    assert _ids(second) == ["ing_old"]
    assert other_filter.status_code == 422
    assert other_filter.json()["error"]["details"][0]["field"] == "cursor"


def test_garbage_cursor_is_a_422_on_cursor(client: TestClient) -> None:
    """A cursor that is not valid encoding answers 422 on the cursor field."""
    response = client.get(_LIST, params={"cursor": "not-base64"})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "cursor"


def without_offset(cursor: str) -> str:
    """Return ``cursor`` with its timestamps re-encoded without a UTC offset."""
    bound, separator, packed = cursor.rpartition(".")
    payload = base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)).decode()
    naive = payload.replace("+00:00", "")
    assert naive != payload
    return f"{bound}{separator}{base64.urlsafe_b64encode(naive.encode()).decode().rstrip('=')}"


def test_cursor_without_a_utc_offset_is_a_422_on_cursor(client: TestClient) -> None:
    """A cursor whose timestamp has no UTC offset answers 422 on the cursor field."""
    cursor = client.get(_LIST, params={"limit": 2}).json()["next_cursor"]

    response = client.get(_LIST, params={"limit": 2, "cursor": without_offset(cursor)})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "cursor"


@pytest.mark.parametrize("created_after", ["2026-11-01", "2026-11-01T09:00:00"])
def test_created_after_without_a_utc_offset_is_a_422_on_created_after(
    client: TestClient, created_after: str
) -> None:
    """A created_after value without a UTC offset answers 422 on the created_after field."""
    response = client.get(_LIST, params={"created_after": created_after})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "created_after"


def test_limit_above_100_is_rejected(client: TestClient) -> None:
    """A limit above 100 answers 422."""
    assert client.get(_LIST, params={"limit": 101}).status_code == 422


def test_reader_token_is_forbidden(client: TestClient, access: AccessFixture) -> None:
    """A reader key gets 403 on both the run list and a single run."""
    headers = access.headers("acme.reader")

    assert client.get(_LIST, headers=headers).status_code == 403
    assert client.get(f"{_LIST}/ing_old", headers=headers).status_code == 403


def test_get_reads_one_run_with_its_connection(client: TestClient) -> None:
    """Reading one run returns the ingestion shape with its status and project."""
    response = client.get(f"{_LIST}/ing_bad")

    assert response.status_code == 200
    assert set(response.json()) == _KEYS
    assert response.json()["status"] == "failed"
    assert response.json()["project_id"] == "demo"


def test_a_blocked_destination_names_the_host_in_error_message(
    client: TestClient, runs: _Runs
) -> None:
    """A run the destination policy refused carries the same detail ``/test`` does."""
    runs.failed_as(
        "ing_bad",
        error_code="destination_blocked",
        detail=(
            "127.0.0.1 resolves to the private address 127.0.0.1; list the host or its "
            "network in HARBORRAG_CONNECTOR_ALLOWED_HOSTS to allow it"
        ),
    )

    response = client.get(f"{_LIST}/ing_bad").json()

    assert response["error_category"] == "destination_blocked"
    assert response["error_message"] == (
        "127.0.0.1 resolves to the private address 127.0.0.1; list the host or its "
        "network in HARBORRAG_CONNECTOR_ALLOWED_HOSTS to allow it"
    )


def test_an_ordinary_failure_leaves_error_message_unset(client: TestClient, runs: _Runs) -> None:
    """A failure that declared no safe detail keeps its message out of the API."""
    runs.failed_as("ing_bad", error_code="source_unavailable")

    response = client.get(f"{_LIST}/ing_bad").json()

    assert response["error_category"] == "source_unavailable"
    assert response["error_message"] is None


def test_a_run_of_another_tenant_is_not_found_and_not_listed(client: TestClient) -> None:
    """A run of another tenant answers 404 and is not listed, as if it did not exist."""
    assert client.get(f"{_LIST}/ing_other").status_code == 404
    assert "ing_other" not in _ids(client.get(_LIST))
    assert client.get(f"{_LIST}/missing").status_code == 404
