"""HTTP contract of ``/v1/admin/schedules``: roles, ETags, status codes and error mapping."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from app_test_schedules import FakeScheduleService
from fastapi.testclient import TestClient
from httpx import Response

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborError,
    ScheduleNotFoundError,
    SourceNotFoundError,
)
from harborrag_core.domain.schedule import ScheduleFilter
from harborrag_runtime.application.control_plane.schedule_models import (
    ScheduleKey,
    ScheduleQuery,
    ScheduleWrite,
    source_schedule_id,
)
from harborrag_runtime.errors import MissingOptionalDependencyError
from harborrag_runtime.ingestion.connections import ConnectionUnavailableError

pytestmark = pytest.mark.unit

_LIST = "/v1/admin/schedules"
# A source's schedule ID is derived from the source, so the tests can name it up front.
_SOURCE_ID = source_schedule_id("demo", "demo-tickets")
_PATH = f"{_LIST}/{_SOURCE_ID}"
_KEY = ScheduleKey("acme", _SOURCE_ID)
_SOURCE_BODY: dict[str, Any] = {
    "project_id": "demo",
    "source_id": "demo-tickets",
    "cron": "0 * * * *",
    "timezone": "Asia/Ho_Chi_Minh",
}
_PATCH_BODY: dict[str, Any] = {"cron": "0 2 * * *"}
_ROUTES = [
    ("GET", _LIST),
    ("POST", _LIST),
    ("GET", _PATH),
    ("PATCH", _PATH),
    ("DELETE", _PATH),
    ("POST", f"{_PATH}/pause"),
    ("POST", f"{_PATH}/resume"),
    ("POST", f"{_PATH}/trigger"),
]
_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", _LIST): _SOURCE_BODY,
    ("PATCH", _PATH): _PATCH_BODY,
}


@pytest.fixture
def schedules() -> FakeScheduleService:
    """The schedule service double that records each call."""
    return FakeScheduleService()


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, schedules: FakeScheduleService, access: AccessFixture
) -> Iterator[TestClient]:
    """An ingestor's client of an app whose schedule service is ``schedules``."""
    service = MockAppService()
    service.schedule_service = schedules
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    settings = ApiSettings(http_rate_default=1000)
    with TestClient(create_fastapi_app(settings)) as test_client:
        test_client.headers.update(access.headers("acme.ingestor"))
        yield test_client


def _error(response: Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def _create(client: TestClient, **changes: Any) -> dict[str, Any]:
    response = client.post(_LIST, json={**_SOURCE_BODY, **changes})
    assert response.status_code == 201, response.json()
    body: dict[str, Any] = response.json()
    return body


def _path_of(schedule_id: str) -> str:
    return f"{_LIST}/{schedule_id}"


@pytest.mark.parametrize(("method", "path"), _ROUTES)
def test_a_reader_is_refused_before_the_service(
    client: TestClient,
    schedules: FakeScheduleService,
    method: str,
    path: str,
    access: AccessFixture,
) -> None:
    """A reader's key gets 403 on every schedule route, before the service is called."""
    response = client.request(
        method,
        path,
        json=_BODIES.get((method, path)),
        headers=access.headers("acme.reader"),
    )

    assert _error(response) == (403, "forbidden")
    assert schedules.calls == []


def test_listing_passes_the_filters_and_the_page(
    client: TestClient, schedules: FakeScheduleService
) -> None:
    """The list route passes every filter, the limit and the cursor to the service."""
    _create(client)

    response = client.get(
        _LIST,
        params={
            "project_id": "demo",
            "connection_ref": "demo/demo-tickets",
            "operation": "start_ingestion",
            "state": "active",
            "due_before": "2026-12-15T10:00:00Z",
            "limit": 5,
            "cursor": "c_1",
        },
    )

    assert response.status_code == 200
    assert [item["schedule_id"] for item in response.json()["items"]] == [_SOURCE_ID]
    assert response.json()["next_cursor"] is None
    assert schedules.calls[-1].arguments == {
        "tenant_id": "acme",
        "query": ScheduleQuery(
            filters=ScheduleFilter(
                project_id="demo",
                connection_id="demo-tickets",
                operation="start_ingestion",
                state="active",
                due_before=datetime(2026, 12, 15, 10, tzinfo=UTC),
            ),
            limit=5,
            cursor="c_1",
        ),
    }


@pytest.mark.parametrize(
    "params",
    [
        {"connection_ref": "demo"},
        {"connection_ref": "demo/demo-tickets/extra"},
        {"project_id": "other", "connection_ref": "demo/demo-tickets"},
    ],
)
def test_a_connection_ref_that_does_not_fit_is_refused(
    client: TestClient, schedules: FakeScheduleService, params: dict[str, str]
) -> None:
    """A malformed or mismatched ``connection_ref`` fails on that field."""
    response = client.get(_LIST, params=params)

    assert _error(response) == (422, "validation_error")
    assert [item["field"] for item in response.json()["error"]["details"]] == ["connection_ref"]
    assert schedules.calls == []


def test_create_answers_201_with_the_defaults(
    client: TestClient, schedules: FakeScheduleService
) -> None:
    response = client.post(_LIST, json=_SOURCE_BODY)

    assert response.status_code == 201
    body = response.json()
    assert body["schedule_id"] == _SOURCE_ID
    assert (body["source_id"], body["connection_ref"]) == ("demo-tickets", "demo/demo-tickets")
    assert (body["enabled"], body["mode"], body["overlap_policy"]) == (True, "incremental", "skip")
    assert {"next_run_at", "last_run_at", "last_success_at"} <= body.keys()
    assert response.headers["Location"] == f"{_LIST}/{_SOURCE_ID}"
    assert response.headers["ETag"] == 'W/"rev-1"'
    write = schedules.calls[-1].arguments["write"]
    assert isinstance(write, ScheduleWrite)
    assert (write.mode, write.if_running, write.cron) == ("incremental", "skip", "0 * * * *")


def test_a_second_schedule_for_a_source_is_409_and_the_first_is_unchanged(
    client: TestClient,
) -> None:
    _create(client)
    before = client.get(_PATH).json()

    response = client.post(_LIST, json={**_SOURCE_BODY, "cron": "0 6 * * *"})

    assert _error(response) == (409, "already_exists")
    assert client.get(_PATH).json() == before


def test_create_with_overlap_queue_and_force_is_stored_as_given(
    client: TestClient, schedules: FakeScheduleService
) -> None:
    body = _create(client, mode="force", overlap_policy="queue")

    assert (body["mode"], body["overlap_policy"], body["input"]["mode"]) == (
        "force",
        "queue",
        "force",
    )
    write = schedules.calls[-1].arguments["write"]
    assert isinstance(write, ScheduleWrite)
    assert (write.mode, write.if_running) == ("force", "queue")


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"cron": "61 * * * *"}, "cron"),
        ({"cron": "* * * * *"}, "cron"),
        ({"timezone": "Mars/Base"}, "timezone"),
        ({"mode": "full"}, "mode"),
        ({"overlap_policy": "cancel_other"}, "overlap_policy"),
        ({"cron": None}, "cron"),
        ({"source_id": ""}, "source_id"),
    ],
    ids=[
        "cron-out-of-range",
        "cron-under-minimum",
        "unknown-timezone",
        "unknown-mode",
        "unknown-overlap-policy",
        "cron-missing",
        "source-empty",
    ],
)
def test_create_names_the_field_of_an_invalid_body(
    client: TestClient, schedules: FakeScheduleService, change: dict[str, Any], field: str
) -> None:
    response = client.post(_LIST, json={**_SOURCE_BODY, **change})

    assert _error(response) == (400, "validation_error")
    assert field in {item["field"] for item in response.json()["error"]["details"]}


def test_a_tenant_the_key_check_refuses_stays_422_on_create(client: TestClient) -> None:
    """Mutant killed: a 400 for every validation error, the key check's own included."""
    response = client.post(_LIST, json=_SOURCE_BODY, headers={"X-Tenant-Id": "*"})

    assert _error(response) == (422, "validation_error")


def test_create_for_an_unknown_source_is_404(
    client: TestClient, schedules: FakeScheduleService
) -> None:
    schedules.error = SourceNotFoundError("source 'demo/nope' not found")

    response = client.post(_LIST, json={**_SOURCE_BODY, "source_id": "nope"})

    assert _error(response) == (404, "not_found")


def test_list_filters_by_source_project_and_enabled(client: TestClient) -> None:
    active = _create(client)
    paused = _create(client, project_id="other", source_id="docs")
    client.post(f"{_path_of(paused['schedule_id'])}/pause", json={"reason": "maintenance"})

    def listed(**params: Any) -> list[str]:
        response = client.get(_LIST, params=params)
        assert response.status_code == 200
        return [item["schedule_id"] for item in response.json()["items"]]

    assert listed(source_id="demo-tickets") == [active["schedule_id"]]
    assert listed(project_id="other") == [paused["schedule_id"]]
    assert listed(enabled="false") == [paused["schedule_id"]]
    assert listed(enabled="true") == [active["schedule_id"]]


def test_list_returns_and_accepts_next_cursor(
    client: TestClient, schedules: FakeScheduleService, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _create(client)
    second = _create(client, source_id="second")

    async def page(tenant_id: str, query: ScheduleQuery) -> dict[str, Any]:
        assert tenant_id == "acme"
        assert query.limit == 1
        return (
            {"items": [first], "next_cursor": "next-page"}
            if query.cursor is None
            else {"items": [second], "next_cursor": None}
        )

    monkeypatch.setattr(schedules, "page", page)
    response = client.get(_LIST, params={"limit": 1})
    assert response.status_code == 200
    assert response.json()["next_cursor"] == "next-page"
    following = client.get(_LIST, params={"limit": 1, "cursor": response.json()["next_cursor"]})
    assert following.status_code == 200
    assert following.json()["items"][0]["schedule_id"] == second["schedule_id"]
    assert following.json()["next_cursor"] is None


def test_list_refuses_enabled_that_contradicts_state(client: TestClient) -> None:
    response = client.get(_LIST, params={"enabled": "true", "state": "paused"})

    assert _error(response) == (422, "validation_error")
    assert [item["field"] for item in response.json()["error"]["details"]] == ["enabled"]


def test_detail_has_the_run_times_and_enabled(client: TestClient) -> None:
    _create(client)

    response = client.get(_PATH)

    assert response.status_code == 200
    body = response.json()
    assert {"next_run_at", "last_run_at", "last_success_at", "enabled"} <= body.keys()
    assert body["enabled"] is True
    assert _error(client.get(_path_of("src_missing"))) == (404, "not_found")


def test_patch_changes_the_cron_and_keeps_the_rest(client: TestClient) -> None:
    created = client.post(
        _LIST, json={**_SOURCE_BODY, "description": "DEMO tickets", "overlap_policy": "queue"}
    )

    response = client.patch(_PATH, json=_PATCH_BODY, headers={"If-Match": created.headers["ETag"]})

    assert response.status_code == 200
    body = response.json()
    assert (body["cron"], body["timezone"]) == ("0 2 * * *", "Asia/Ho_Chi_Minh")
    assert (body["overlap_policy"], body["description"], body["enabled"]) == (
        "queue",
        "DEMO tickets",
        True,
    )
    assert response.headers["ETag"] == 'W/"rev-2"'


def test_patch_with_a_stale_etag_is_412_and_changes_nothing(client: TestClient) -> None:
    _create(client)

    response = client.patch(_PATH, json=_PATCH_BODY, headers={"If-Match": 'W/"rev-7"'})

    assert _error(response) == (412, "precondition_failed")
    assert client.get(_PATH).json()["cron"] == "0 * * * *"


@pytest.mark.parametrize("body", [{}, {"cron": None}], ids=["nothing", "null-only"])
def test_patch_that_changes_nothing_is_400(client: TestClient, body: dict[str, Any]) -> None:
    _create(client)

    response = client.patch(_PATH, json=body)

    assert _error(response) == (400, "validation_error")


def test_patch_of_an_unknown_schedule_is_404(client: TestClient) -> None:
    assert _error(client.patch(_path_of("src_missing"), json=_PATCH_BODY)) == (404, "not_found")


def test_a_timetable_rule_in_a_patch_names_the_field(client: TestClient) -> None:
    _create(client)

    response = client.patch(_PATH, json={"cron": "61 * * * *"})

    assert _error(response) == (400, "validation_error")
    assert "cron" in {item["field"] for item in response.json()["error"]["details"]}


_MISSING = ScheduleNotFoundError("schedule 'src_missing' not found")
_DELETING = ConnectionUnavailableError("connection 'demo/demo-tickets' is being deleted")


@pytest.mark.parametrize(
    ("error", "route", "expected"),
    [
        (_MISSING, ("GET", _PATH), (404, "not_found")),
        (_MISSING, ("DELETE", _PATH), (404, "not_found")),
        (_MISSING, ("POST", f"{_PATH}/resume"), (404, "not_found")),
        (_MISSING, ("PATCH", _PATH), (404, "not_found")),
        (_DELETING, ("POST", _LIST), (409, "invalid_state")),
        (_DELETING, ("PATCH", _PATH), (409, "invalid_state")),
        (
            HarborAlreadyRunningError("a run is in progress", details={"ingestion_id": "ing_92"}),
            ("POST", f"{_PATH}/trigger"),
            (409, "already_running"),
        ),
        (_DELETING, ("POST", f"{_PATH}/trigger"), (409, "invalid_state")),
    ],
    ids=[
        "get-missing",
        "delete-missing",
        "resume-missing",
        "patch-missing",
        "create-deleting-connection",
        "patch-deleting-connection",
        "trigger-running",
        "trigger-deleting",
    ],
)
def test_a_service_error_keeps_its_status_and_code(
    client: TestClient,
    schedules: FakeScheduleService,
    error: HarborError,
    route: tuple[str, str],
    expected: tuple[int, str],
) -> None:
    """Each schedule service error keeps its status, code and details."""
    schedules.error = error
    method, path = route

    response = client.request(method, path, json=_BODIES.get(route))

    assert _error(response) == expected
    assert response.json()["error"]["details"] == (getattr(error, "details", None) or None)


def test_delete_answers_204_and_the_schedule_is_gone(client: TestClient) -> None:
    """A DELETE answers 204 with no body, and the schedule then reads as 404."""
    _create(client)

    deleted = client.delete(_PATH)

    assert (deleted.status_code, deleted.content) == (204, b"")
    assert _error(client.get(_PATH)) == (404, "not_found")


def test_pause_records_the_reason_and_resume_clears_the_pause(
    client: TestClient, schedules: FakeScheduleService, access: AccessFixture
) -> None:
    """A pause records its reason and author; a resume clears the pause."""
    _create(client)

    paused = client.post(f"{_PATH}/pause", json={"reason": "Jira maintenance window"})
    resumed = client.post(f"{_PATH}/resume")

    assert paused.status_code == 200
    assert paused.json()["state"] == "paused"
    assert paused.json()["paused"]["reason"] == "Jira maintenance window"
    assert paused.json()["paused"]["by"] == access.principal_id("acme.ingestor")
    assert (resumed.status_code, resumed.json()["state"], resumed.json()["paused"]) == (
        200,
        "active",
        None,
    )
    assert schedules.calls[-1].arguments == {
        "key": _KEY,
        "actor": access.principal_id("acme.ingestor"),
    }
    assert (paused.headers["ETag"], resumed.headers["ETag"]) == ('W/"rev-2"', 'W/"rev-3"')


def test_pausing_twice_keeps_the_first_reason_and_resuming_twice_is_a_no_op(
    client: TestClient,
) -> None:
    _create(client)

    first = client.post(f"{_PATH}/pause", json={"reason": "first"})
    second = client.post(f"{_PATH}/pause", json={"reason": "second"})
    resumed = client.post(f"{_PATH}/resume")
    resumed_again = client.post(f"{_PATH}/resume")

    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json()["paused"]["reason"] == "first"
    assert second.json()["enabled"] is False
    assert (resumed.status_code, resumed.json()["enabled"]) == (200, True)
    assert (resumed_again.status_code, resumed_again.json()["enabled"]) == (200, True)


def test_the_etag_of_a_pause_lets_the_next_patch_through(client: TestClient) -> None:
    _create(client)
    paused = client.post(f"{_PATH}/pause")

    patched = client.patch(_PATH, json=_PATCH_BODY, headers={"If-Match": paused.headers["ETag"]})

    assert (patched.status_code, patched.headers["ETag"]) == (200, 'W/"rev-3"')


def test_pause_without_a_body_passes_no_reason(
    client: TestClient, schedules: FakeScheduleService, access: AccessFixture
) -> None:
    """A pause with no body passes no reason to the service."""
    _create(client)

    response = client.post(f"{_PATH}/pause")

    assert response.status_code == 200
    assert response.json()["state"] == "paused"
    assert schedules.calls[-1].arguments == {
        "key": _KEY,
        "reason": None,
        "actor": access.principal_id("acme.ingestor"),
    }


def test_trigger_answers_202_with_the_run_acting_as_the_schedule(client: TestClient) -> None:
    """A trigger answers 202 with the run's ``Location``, started by the schedule."""
    _create(client)

    response = client.post(f"{_PATH}/trigger")

    assert response.status_code == 202
    assert response.headers["Location"] == f"/v1/admin/ingestions/{response.json()['ingestion_id']}"
    assert response.json()["triggered_by"] == {
        "principal_type": "schedule",
        "principal_id": _SOURCE_ID,
    }


@pytest.mark.parametrize(("method", "path"), _ROUTES)
def test_a_missing_token_is_401_on_every_route(
    monkeypatch: pytest.MonkeyPatch, schedules: FakeScheduleService, method: str, path: str
) -> None:
    service = MockAppService()
    service.schedule_service = schedules
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    with TestClient(create_fastapi_app(ApiSettings(http_rate_default=1000))) as anonymous:
        response = anonymous.request(method, path, json=_BODIES.get((method, path)))

    assert _error(response) == (401, "unauthenticated")
    assert schedules.calls == []


def test_the_openapi_page_lists_the_schedule_routes_with_examples(client: TestClient) -> None:
    document = client.get("/openapi.json").json()

    paths = document["paths"]
    assert {"post", "get"} <= paths["/v1/admin/schedules"].keys()
    assert {"patch", "get", "delete"} <= paths["/v1/admin/schedules/{schedule_id}"].keys()
    assert "put" not in paths["/v1/admin/schedules/{schedule_id}"]
    assert set(paths["/v1/admin/schedules"]["post"]["responses"]) >= {"201", "400", "404", "409"}
    assert set(paths["/v1/admin/schedules/{schedule_id}"]["patch"]["responses"]) >= {
        "200",
        "404",
        "412",
        "400",
    }
    components = document["components"]["schemas"]
    assert components["ScheduleCreateRequest"]["examples"]
    assert components["SchedulePatchRequest"]["examples"]


class _SlotWorker:
    """App-service stand-in whose slot worker raises each scripted outcome in turn."""

    def __init__(self, *outcomes: BaseException | None) -> None:
        self.outcomes = list(outcomes)
        self.starts = 0

    async def run_schedule_slots(self) -> None:
        self.starts += 1
        outcome = self.outcomes.pop(0)
        if outcome is not None:
            raise outcome


@pytest.mark.parametrize(
    ("outcomes", "starts"),
    [
        ((None,), 1),
        ((ImportError("temporalio"),), 1),
        ((MissingOptionalDependencyError("install the temporal extra"),), 1),
        ((RuntimeError("worker lost"), RuntimeError("worker lost"), None), 3),
    ],
    ids=["returns", "no-temporal-sdk", "no-temporal-extra", "restarts-after-failures"],
)
def test_the_slot_worker_restarts_only_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, outcomes: tuple[BaseException | None, ...], starts: int
) -> None:
    """The slot worker restarts after a failure, and stops on a return or a missing SDK."""
    monkeypatch.setattr(api_app, "_SCHEDULE_SLOT_RESTART_INTERVAL_SECONDS", 0)
    worker = _SlotWorker(*outcomes)

    app = SimpleNamespace(state=SimpleNamespace(app_service=worker))

    asyncio.run(api_app._run_schedule_slots(app))  # type: ignore[arg-type]  # reads only app.state

    assert worker.starts == starts
