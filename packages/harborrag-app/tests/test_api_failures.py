"""``GET /v1/admin/failures`` and ``POST /v1/admin/failures/retry`` under editor."""

from __future__ import annotations

import base64
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from test_api_admin_connections import _BODY, _PATH
from test_api_admin_ingestion_reads import without_offset

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.contracts.errors import IngestionNotFoundError, IngestionRetryConflictError
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import (
    FailurePage,
    IngestionTask,
    IngestionTaskState,
    StoredFailure,
)
from harborrag_engine.ingestion.failure_inbox import FailureInboxService
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = pytest.mark.unit

_LIST = "/v1/admin/failures"
_RETRY = "/v1/admin/failures/retry"
_T0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
_ITEM_KEYS = {
    "failure_id",
    "ingestion_id",
    "connection_ref",
    "document_ref",
    "title",
    "stage",
    "error_category",
    "message",
    "attempts",
    "retryable",
    "resolved",
    "created_at",
}


def _failure_id(task_id: str, document_id: str) -> str:
    raw = f"{task_id}\n{document_id}".encode()
    return "fail_" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


class _Runs:
    """In-memory run registry with the failure inbox semantics of the real one."""

    def __init__(self) -> None:
        self.tasks: dict[str, IngestionTask] = {}
        self.failures: list[StoredFailure] = []
        self.selects: list[dict[str, Any]] = []

    def task(
        self, task_id: str, *, tenant: str, source_key: str, retry_of: str | None = None
    ) -> None:
        request: dict[str, Any] = {"tenant_id": tenant, "connection_id": source_key}
        if retry_of:
            request["retry_of"] = retry_of
        self.tasks[task_id] = IngestionTask(
            task_id=task_id,
            source_scope_id=f"scope-{source_key}",
            status=IngestionTaskState.FAILED,
            request=request,
            submitted_at=_T0,
        )

    def fail(  # noqa: PLR0913 - test builder
        self,
        task_id: str,
        document_id: str,
        *,
        source_key: str,
        minutes: int = 0,
        code: str | None = "parse_failed",
        stage: str | None = "ParseAndNormalize",
        retryable: bool = True,
        resolved: bool = False,
        attempts: int = 1,
        title: str | None = None,
    ) -> None:
        result: dict[str, object] = {
            "retryable": retryable,
            "source_item_id": f"item-{document_id}",
        }
        if title is not None:
            result["title"] = title
        if code:
            result["safe_error_code"] = code
        if stage:
            result["failure_stage"] = stage
        self.failures.append(
            StoredFailure(
                task_id=task_id,
                document_id=document_id,
                source_key=source_key,
                result=result,
                failed_at=_T0 + timedelta(minutes=minutes),
                attempts=attempts,
                resolved=resolved,
            )
        )

    async def get(self, task_id: str) -> IngestionTask | None:
        return self.tasks.get(task_id)

    def _matching(  # noqa: PLR0913 - mirrors the registry filters
        self,
        *,
        source_keys: frozenset[str] | None,
        error_category: str | None,
        internal_stages: frozenset[str] | None,
        known_stages: frozenset[str] | None,
        resolved: bool,
        q: str | None = None,
    ) -> list[StoredFailure]:
        def stage_ok(item: StoredFailure) -> bool:
            stage = item.result.get("failure_stage")
            if internal_stages is None or stage in internal_stages:
                return True
            return known_stages is not None and stage not in known_stages

        return sorted(
            (
                item
                for item in self.failures
                if item.resolved is resolved
                and (source_keys is None or item.source_key in source_keys)
                and (
                    error_category is None
                    or item.result.get("safe_error_code", "unknown") == error_category
                )
                and stage_ok(item)
                and (
                    q is None
                    or q.lower()
                    in f"{item.document_id} {item.result.get('source_item_id')}".lower()
                )
            ),
            key=lambda item: (item.failed_at, item.task_id, item.document_id),
            reverse=True,
        )

    async def failure_page(  # noqa: PLR0913 - mirrors the registry
        self,
        *,
        tenant_id: str,
        source_keys: frozenset[str] | None,
        error_category: str | None,
        internal_stages: frozenset[str] | None,
        resolved: bool,
        q: str | None,
        before: tuple[datetime, str, str] | None,
        limit: int,
        include_total: bool,
        known_stages: frozenset[str] | None = None,
    ) -> FailurePage:
        found = self._matching(
            source_keys=source_keys,
            error_category=error_category,
            internal_stages=internal_stages,
            known_stages=known_stages,
            resolved=resolved,
            q=q,
        )
        counts: dict[str, int] = {}
        for item in found:
            code = str(item.result.get("safe_error_code", "unknown"))
            counts[code] = counts.get(code, 0) + 1
        if before is not None:
            found = [i for i in found if (i.failed_at, i.task_id, i.document_id) < before]
        return FailurePage(
            items=tuple(found[:limit]),
            has_more=len(found) > limit,
            counts=counts,
            total=sum(counts.values()) if include_total else None,
        )

    async def failures_for_retry(  # noqa: PLR0913 - mirrors the registry
        self,
        *,
        tenant_id: str,
        keys: Sequence[tuple[str, str]] | None,
        source_keys: frozenset[str] | None,
        error_category: str | None,
        internal_stages: frozenset[str] | None,
        limit: int = 1000,
        known_stages: frozenset[str] | None = None,
    ) -> tuple[StoredFailure, ...]:
        self.selects.append({"internal_stages": internal_stages, "known_stages": known_stages})
        found = self._matching(
            source_keys=source_keys,
            error_category=error_category,
            internal_stages=internal_stages,
            known_stages=known_stages,
            resolved=False,
        )
        return tuple(
            item
            for item in found
            if item.result.get("retryable") is True
            and (keys is None or (item.task_id, item.document_id) in keys)
        )[:limit]


class _Actions:
    """Starts one retry run per call, as the application service does."""

    def __init__(self, runs: _Runs) -> None:
        self._runs = runs
        self.failing: dict[str, Exception] = {}
        self.calls: list[dict[str, Any]] = []

    async def retry_failures(
        self, *, task_id: str, document_ids: Sequence[str], **kwargs: object
    ) -> dict[str, object]:
        self.calls.append({"task_id": task_id, "document_ids": list(document_ids), **kwargs})
        if task_id in self.failing:
            raise self.failing[task_id]
        original = self._runs.tasks[task_id]
        retry_id = f"retry-{len(self.calls)}"
        self._runs.task(
            retry_id,
            tenant=original.request["tenant_id"],
            source_key=original.request["connection_id"],
            retry_of=task_id,
        )
        return {
            "task_id": task_id,
            "retry_task_id": retry_id,
            "accepted_document_count": len(document_ids),
        }


class _App(MockAppService):
    def __init__(self, world: ConnectionWorld, runs: _Runs, actions: _Actions) -> None:
        super().__init__()
        self.connection_service = world.service
        self.failure_inbox = FailureInboxService(
            connections=lambda: world.control_plane.connections,
            runs=_provide(runs),
            actions=actions,  # type: ignore[arg-type]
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
def actions(runs: _Runs) -> _Actions:
    """The fake ingestion actions that retry failures of the run store."""
    return _Actions(runs)


@pytest.fixture
def keys() -> dict[str, str]:
    """A map from connection ID to source key, filled once the client has run."""
    return {}


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch,
    runs: _Runs,
    actions: _Actions,
    keys: dict[str, str],
    access: AccessFixture,
) -> Iterator[TestClient]:
    """A test client signed in as the acme ingestor, with two demo connections created."""
    world = connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])
    monkeypatch.setattr(api_app, "select_app_service", lambda: (_App(world, runs, actions), "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app) as test_client:
        test_client.headers.update(access.headers("acme.ingestor"))
        test_client.headers["X-Tenant-Id"] = "acme"
        assert test_client.put(_PATH, json=_BODY).status_code == 201
        wiki = "/v1/admin/projects/demo/connections/demo-wiki"
        assert test_client.put(wiki, json=_BODY).status_code == 201
        keys.update(
            {
                c.connection_id: c.source_key
                for c in world.control_plane.connections.connections.values()
            }
        )
        yield test_client


@pytest.fixture
def seeded(runs: _Runs, keys: dict[str, str], client: TestClient) -> _Runs:
    """The run store seeded with failures of both connections, one of them resolved."""
    tickets, wiki = keys["demo-tickets"], keys["demo-wiki"]
    runs.task("run-1", tenant="acme", source_key=tickets)
    runs.task("run-wiki", tenant="acme", source_key=wiki)
    for index in range(12):
        runs.fail("run-1", f"doc-parse-{index:02d}", source_key=tickets, minutes=index)
    for index in range(3):
        runs.fail(
            "run-1",
            f"doc-auth-{index}",
            source_key=tickets,
            minutes=20 + index,
            code="auth_expired",
            stage="FetchAndCaptureRaw",
        )
    runs.fail(
        "run-1", "doc-fatal", source_key=tickets, minutes=40, code="bad_input", retryable=False
    )
    runs.fail("run-1", "doc-done", source_key=tickets, minutes=41, resolved=True)
    runs.fail("run-wiki", "doc-wiki", source_key=wiki, minutes=50)
    return runs


def test_page_answers_the_failure_shape_with_counts_for_an_editor(
    client: TestClient, seeded: _Runs
) -> None:
    """An editor gets a failure page with counts, total on request, a cursor and items."""
    response = client.get(
        _LIST, params={"connection_ref": "demo/demo-tickets", "limit": 3, "include_total": "true"}
    )

    body = response.json()
    assert response.status_code == 200
    assert body["counts"] == {"parse_failed": 12, "auth_expired": 3, "bad_input": 1}
    assert body["total"] == 16
    assert body["next_cursor"]
    first = body["items"][0]
    assert set(first) == _ITEM_KEYS
    assert first == {
        "failure_id": _failure_id("run-1", "doc-fatal"),
        "ingestion_id": "run-1",
        "connection_ref": "demo/demo-tickets",
        "document_ref": "item-doc-fatal",
        "title": None,
        "stage": "interpret",
        "error_category": "bad_input",
        "message": "Document ingestion failed: bad_input",
        "attempts": 1,
        "retryable": False,
        "resolved": False,
        "created_at": (_T0 + timedelta(minutes=40)).isoformat().replace("+00:00", "Z"),
    }


def test_total_is_absent_unless_requested_and_cursor_walks_all_pages(
    client: TestClient, seeded: _Runs
) -> None:
    """The total is omitted unless requested, and the cursor lists all 17 failures once."""
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 5, **({"cursor": cursor} if cursor else {})}
        body = client.get(_LIST, params=params).json()
        assert "total" not in body
        seen.extend(item["failure_id"] for item in body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert len(seen) == len(set(seen)) == 17


def test_resolved_flag_lists_resolved_failures(client: TestClient, seeded: _Runs) -> None:
    """The resolved filter lists only the resolved failures."""
    body = client.get(_LIST, params={"resolved": "true"}).json()

    assert [item["document_ref"] for item in body["items"]] == ["item-doc-done"]
    assert body["items"][0]["resolved"] is True


def test_stage_capture_also_matches_missing_and_unknown_stages(
    client: TestClient, seeded: _Runs, keys: dict[str, str]
) -> None:
    """The capture filter also returns failures with no or unknown stage, interpret does not."""
    wiki = keys["demo-wiki"]
    seeded.fail("run-wiki", "doc-bare", source_key=wiki, minutes=60, stage=None)
    seeded.fail("run-wiki", "doc-odd", source_key=wiki, minutes=61, stage="Brand New")

    capture = client.get(_LIST, params={"stage": "capture", "limit": 100}).json()
    interpret = client.get(_LIST, params={"stage": "interpret", "limit": 100}).json()

    capture_refs = {item["document_ref"] for item in capture["items"]}
    assert {"item-doc-bare", "item-doc-odd", "item-doc-auth-0"} <= capture_refs
    assert "item-doc-parse-00" not in capture_refs
    assert {item["stage"] for item in capture["items"]} == {"capture"}
    assert "item-doc-bare" not in {item["document_ref"] for item in interpret["items"]}


def test_error_category_unknown_matches_failures_without_a_code(
    client: TestClient, seeded: _Runs, keys: dict[str, str]
) -> None:
    """The unknown category matches failures that have no error code and counts them."""
    seeded.fail("run-wiki", "doc-bare", source_key=keys["demo-wiki"], minutes=60, code=None)

    body = client.get(_LIST, params={"error_category": "unknown"}).json()

    assert [item["document_ref"] for item in body["items"]] == ["item-doc-bare"]
    assert body["items"][0]["error_category"] == "unknown"
    assert body["counts"] == {"unknown": 1}


def test_document_ref_keeps_the_source_id_beside_the_title(
    client: TestClient, seeded: _Runs, keys: dict[str, str]
) -> None:
    """A connector like SharePoint stores an opaque ``source_item_id``; ``document_ref``
    keeps that id as the unique reference, and the readable ``title`` rides alongside it.
    """
    seeded.fail("run-wiki", "doc-sp", source_key=keys["demo-wiki"], minutes=61, title="Report.pdf")

    body = client.get(_LIST, params={"q": "doc-sp"}).json()

    assert [item["document_ref"] for item in body["items"]] == ["item-doc-sp"]
    assert [item["title"] for item in body["items"]] == ["Report.pdf"]


def test_a_blank_stored_title_is_null(
    client: TestClient, seeded: _Runs, keys: dict[str, str]
) -> None:
    seeded.fail("run-wiki", "doc-blank", source_key=keys["demo-wiki"], minutes=61, title="")

    body = client.get(_LIST, params={"q": "doc-blank"}).json()

    assert [item["title"] for item in body["items"]] == [None]


def test_filters_narrow_by_project_connection_and_category(
    client: TestClient, seeded: _Runs
) -> None:
    """The connection, project, category and text filters each narrow the failure list."""
    wiki = client.get(_LIST, params={"connection_ref": "demo/demo-wiki"}).json()
    nowhere = client.get(_LIST, params={"project_id": "nope"}).json()
    auth = client.get(_LIST, params={"error_category": "auth_expired"}).json()
    text = client.get(_LIST, params={"q": "doc-wiki"}).json()

    assert [item["document_ref"] for item in wiki["items"]] == ["item-doc-wiki"]
    assert nowhere["items"] == []
    assert auth["counts"] == {"auth_expired": 3}
    assert [item["document_ref"] for item in text["items"]] == ["item-doc-wiki"]


def test_cursor_is_bound_to_its_filters_and_garbage_is_a_422(
    client: TestClient, seeded: _Runs
) -> None:
    """A cursor reused with another filter, or one that is not a cursor, answers 422."""
    cursor = client.get(_LIST, params={"limit": 2}).json()["next_cursor"]

    other = client.get(
        _LIST, params={"limit": 2, "cursor": cursor, "error_category": "parse_failed"}
    )
    garbage = client.get(_LIST, params={"cursor": "not-a-cursor"})

    assert other.status_code == 422
    assert other.json()["error"]["details"][0]["field"] == "cursor"
    assert garbage.status_code == 422


def test_cursor_without_a_utc_offset_is_a_422_on_cursor(client: TestClient, seeded: _Runs) -> None:
    """A cursor whose timestamp has no UTC offset answers 422 on the cursor field."""
    cursor = client.get(_LIST, params={"limit": 2}).json()["next_cursor"]

    response = client.get(_LIST, params={"limit": 2, "cursor": without_offset(cursor)})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "cursor"


def test_reader_is_forbidden_on_both_routes(client: TestClient, access: AccessFixture) -> None:
    """A reader key gets 403 on both listing and retrying failures."""
    headers = access.headers("acme.reader")

    assert client.get(_LIST, headers=headers).status_code == 403
    assert client.post(_RETRY, headers=headers, json={"filter": {}}).status_code == 403


def test_retry_by_filter_starts_one_run_of_the_root(
    client: TestClient, seeded: _Runs, actions: _Actions, access: AccessFixture
) -> None:
    """Retrying by filter starts one retry of the root run and queues its 12 failures."""
    response = client.post(
        _RETRY,
        json={"filter": {"connection_ref": "demo/demo-tickets", "error_category": "parse_failed"}},
    )

    assert response.status_code == 202
    assert response.json() == {
        "ingestion_id": "retry-1",
        "ingestion_ids": ["retry-1"],
        "queued": 12,
    }
    assert len(actions.calls) == 1
    assert actions.calls[0]["task_id"] == "run-1"
    assert len(actions.calls[0]["document_ids"]) == 12
    assert actions.calls[0]["actor"] == access.principal_id("acme.ingestor")
    assert seeded.tasks["retry-1"].request["retry_of"] == "run-1"


def test_retry_by_ids_queues_only_those_failures(
    client: TestClient, seeded: _Runs, actions: _Actions
) -> None:
    """Retrying by failure ID queues only the named failure."""
    response = client.post(_RETRY, json={"ids": [_failure_id("run-1", "doc-parse-03")]})

    assert response.status_code == 202
    assert response.json() == {"ingestion_id": "retry-1", "ingestion_ids": ["retry-1"], "queued": 1}
    assert actions.calls[0]["document_ids"] == ["doc-parse-03"]


def test_retry_skips_resolved_and_not_retryable_failures(
    client: TestClient, seeded: _Runs, actions: _Actions
) -> None:
    """Retrying a fatal and a resolved failure answers 409 invalid_state and starts no run."""
    response = client.post(
        _RETRY, json={"ids": [_failure_id("run-1", "doc-fatal"), _failure_id("run-1", "doc-done")]}
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"
    assert actions.calls == []


def test_retry_with_nothing_selected_starts_no_run(
    client: TestClient, seeded: _Runs, actions: _Actions
) -> None:
    """A retry filter that matches no failure answers 409 and starts no run."""
    response = client.post(_RETRY, json={"filter": {"error_category": "no_such_category"}})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"
    assert "no retryable failures match" in response.json()["error"]["message"]
    assert actions.calls == []
    assert set(seeded.tasks) == {"run-1", "run-wiki"}


@pytest.mark.parametrize(
    "body",
    [{}, {"ids": ["fail_x"], "filter": {}}, {"ids": []}, {"filter": {"stage": "nope"}}],
)
def test_retry_needs_exactly_one_of_ids_or_filter(client: TestClient, body: dict[str, Any]) -> None:
    """A retry body with both or neither of ids and filter answers 422 validation_error."""
    response = client.post(_RETRY, json=body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_an_undecodable_failure_id_is_a_422_on_ids(client: TestClient) -> None:
    """A failure ID that cannot be decoded answers 422 on the ids field."""
    response = client.post(_RETRY, json={"ids": ["fail_!!!", "not-prefixed"]})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "ids"


def test_failures_of_a_retry_run_are_retried_through_the_root(
    client: TestClient, seeded: _Runs, actions: _Actions, keys: dict[str, str]
) -> None:
    """Failures of a retry-of-a-retry run are retried through the original root run."""
    tickets = keys["demo-tickets"]
    seeded.task("retry-old", tenant="acme", source_key=tickets, retry_of="run-1")
    seeded.task("retry-older", tenant="acme", source_key=tickets, retry_of="retry-old")
    seeded.fail(
        "retry-older", "doc-again", source_key=tickets, minutes=70, code="again", attempts=2
    )

    response = client.post(_RETRY, json={"filter": {"error_category": "again"}})

    assert response.json()["queued"] == 1
    assert actions.calls[0]["task_id"] == "run-1"
    assert actions.calls[0]["document_ids"] == ["doc-again"]


def test_two_roots_start_two_runs_and_queued_is_summed(
    client: TestClient, seeded: _Runs, actions: _Actions
) -> None:
    """A filter matching two root runs starts two retries and sums the queued count."""
    response = client.post(_RETRY, json={"filter": {"error_category": "parse_failed"}})

    assert response.status_code == 202
    body = response.json()
    assert body["ingestion_ids"] == ["retry-1", "retry-2"]
    assert body["ingestion_id"] == "retry-1"
    assert body["queued"] == 13
    assert {call["task_id"] for call in actions.calls} == {"run-1", "run-wiki"}


def test_retry_stage_capture_filter_passes_the_known_stages(
    client: TestClient, seeded: _Runs
) -> None:
    """The capture and interpret stage filters select the internal stages they stand for."""
    client.post(_RETRY, json={"filter": {"stage": "capture"}})
    client.post(_RETRY, json={"filter": {"stage": "interpret"}})

    capture, interpret = seeded.selects
    assert capture["internal_stages"] == {"FetchAndCaptureRaw"}
    assert capture["known_stages"] and "ParseAndNormalize" in capture["known_stages"]
    assert interpret["known_stages"] is None
    assert interpret["internal_stages"] == {"ParseAndNormalize", "ChunkAndValidate"}


def test_a_root_that_fails_is_skipped_and_the_others_are_reported(
    client: TestClient, seeded: _Runs, actions: _Actions, keys: dict[str, str]
) -> None:
    """A root whose retry conflicts is skipped, and the other roots are still reported."""
    seeded.task("run-3", tenant="acme", source_key=keys["demo-tickets"])
    seeded.fail("run-3", "doc-three", source_key=keys["demo-tickets"], minutes=80)
    actions.failing["run-wiki"] = IngestionRetryConflictError("root is still running")

    response = client.post(_RETRY, json={"filter": {"error_category": "parse_failed"}})

    assert response.status_code == 202
    body = response.json()
    assert body["ingestion_ids"] == ["retry-1", "retry-3"]
    assert body["ingestion_id"] == "retry-1"
    assert body["queued"] == 13
    assert [call["task_id"] for call in actions.calls] == ["run-3", "run-wiki", "run-1"]


def test_when_every_root_fails_the_first_error_is_answered(
    client: TestClient, seeded: _Runs, actions: _Actions
) -> None:
    """When every root's retry fails, the response is the first error, a 404 not_found."""
    actions.failing["run-1"] = IngestionRetryConflictError("no matching retryable failures")
    actions.failing["run-wiki"] = IngestionNotFoundError("run gone")

    response = client.post(_RETRY, json={"filter": {"error_category": "parse_failed"}})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
