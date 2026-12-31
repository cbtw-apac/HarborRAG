"""``GET /v1/admin/ingestions/{ingestion_id}/documents`` and ``/events`` under editor."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from test_api_admin_ingestion_reads import without_offset

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import (
    IngestionTask,
    IngestionTaskState,
    StoredTaskDocumentResult,
    TaskDocumentPage,
)
from harborrag_engine.control_plane.connection_views import IngestionLinks
from harborrag_engine.ingestion.operations import IngestionOperations
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = pytest.mark.unit

_URL = "/v1/admin/ingestions/ing_1/documents"
_ITEM_KEYS = {
    "document_ref",
    "title",
    "document_id",
    "status",
    "stage",
    "error_category",
    "duration_ms",
}
_T0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


class _Runs:
    """Run registry double holding one run per tenant and its stored document results."""

    def __init__(self) -> None:
        self.tasks = {
            "ing_1": self._task("ing_1", "acme"),
            "ing_other": self._task("ing_other", "globex"),
        }
        self.results: list[StoredTaskDocumentResult] = []

    @staticmethod
    def _task(task_id: str, tenant: str) -> IngestionTask:
        return IngestionTask(
            task_id=task_id,
            source_scope_id="scope",
            status=IngestionTaskState.COMPLETED,
            request={"tenant_id": tenant, "connection_id": "x/y"},
            submitted_at=_T0,
        )

    def add(self, document_id: str, status: str, age: int, **result: object) -> None:
        self.results.append(
            StoredTaskDocumentResult(
                task_id="ing_1",
                document_id=document_id,
                document_version_id=None,
                status=status,
                result=dict(result),
                updated_at=_T0 + timedelta(minutes=age),
            )
        )

    async def get(self, task_id: str) -> IngestionTask | None:
        return self.tasks.get(task_id)

    async def progress(self, task_id: str) -> dict[str, int]:
        return {}

    async def failure_stages_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        return {}

    async def document_results_page(  # noqa: PLR0913 - mirrors the registry
        self,
        task_id: str,
        *,
        statuses: Sequence[str] | None = None,
        after_updated_at: datetime | None = None,
        after_document_id: str | None = None,
        limit: int = 50,
    ) -> TaskDocumentPage:
        found = sorted(
            (
                result
                for result in self.results
                if result.task_id == task_id
                and (statuses is None or result.status in statuses)
                and (
                    after_updated_at is None
                    or (result.updated_at, result.document_id)
                    > (after_updated_at, after_document_id)
                )
            ),
            key=lambda result: (result.updated_at, result.document_id),
        )
        return TaskDocumentPage(tuple(found[:limit]), has_more=len(found) > limit)


class _App(MockAppService):
    def __init__(self, world: ConnectionWorld, runs: _Runs) -> None:
        super().__init__()

        async def provider() -> _Runs:
            return runs

        self.ingestion_operations = IngestionOperations(
            connections=lambda: world.control_plane.connections,
            runs=provider,  # type: ignore[arg-type]
            links=IngestionLinks(None, "default", None),
            actions=world.submitter,  # type: ignore[arg-type]
        )


@pytest.fixture
def runs() -> _Runs:
    """A run store holding five documents of one run, one in each of five states."""
    stored = _Runs()
    stored.add("doc-a", "published", 0, source_item_id="wiki/a.md")
    stored.add("doc-b", "unchanged", 1)
    stored.add(
        "doc-c",
        "failed",
        2,
        failure_stage="ParseAndNormalize",
        safe_error_code="parse_failed",
        title="Alex Example Runbook",
    )
    stored.add("doc-d", "removed", 3)
    stored.add("doc-e", "cancelled", 4)
    return stored


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, runs: _Runs, access: AccessFixture
) -> Iterator[TestClient]:
    """A test client signed in as the acme ingestor, over the run store."""
    world = connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])
    monkeypatch.setattr(api_app, "select_app_service", lambda: (_App(world, runs), "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app) as test_client:
        test_client.headers.update(access.headers("acme.ingestor"))
        test_client.headers["X-Tenant-Id"] = "acme"
        yield test_client


def test_page_lists_succeeded_skipped_and_failed_in_the_explorer_shape(client: TestClient) -> None:
    """The documents page lists succeeded, skipped and failed documents in the item shape."""
    response = client.get(_URL)

    assert response.status_code == 200
    items = response.json()["items"]
    assert all(set(item) == _ITEM_KEYS for item in items)
    assert items == [
        {
            "document_ref": "wiki/a.md",
            "title": None,
            "document_id": "doc-a",
            "status": "succeeded",
            "stage": "publish",
            "error_category": None,
            "duration_ms": None,
        },
        {
            "document_ref": "doc-b",
            "title": None,
            "document_id": "doc-b",
            "status": "skipped",
            "stage": "publish",
            "error_category": None,
            "duration_ms": None,
        },
        {
            "document_ref": "doc-c",
            "title": "Alex Example Runbook",
            "document_id": "doc-c",
            "status": "failed",
            "stage": "interpret",
            "error_category": "parse_failed",
            "duration_ms": None,
        },
    ]
    assert response.json()["next_cursor"] is None


def test_status_filter_keeps_one_status(client: TestClient) -> None:
    """The status filter returns only the succeeded, skipped or failed documents asked for."""
    failed = client.get(_URL, params={"status": "failed"}).json()["items"]
    succeeded = client.get(_URL, params={"status": "succeeded"}).json()["items"]
    skipped = client.get(_URL, params={"status": "skipped"}).json()["items"]

    assert [item["document_id"] for item in failed] == ["doc-c"]
    assert [item["document_id"] for item in succeeded] == ["doc-a"]
    assert [item["document_id"] for item in skipped] == ["doc-b"]


def test_document_ref_keeps_the_source_id_beside_the_title(
    monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> None:
    """A connector like SharePoint stores an opaque ``source_item_id``; ``document_ref``
    keeps that id as the unique reference, and the readable ``title`` rides alongside it.
    """
    stored = _Runs()
    stored.add(
        "doc-sp",
        "published",
        0,
        source_item_id="sharepoint://site/drive/item-id",
        title="Report.pdf",
    )
    world = connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])
    monkeypatch.setattr(api_app, "select_app_service", lambda: (_App(world, stored), "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app, headers=access.headers("acme.ingestor")) as client:
        items = client.get(_URL).json()["items"]

    assert items == [
        {
            "document_ref": "sharepoint://site/drive/item-id",
            "title": "Report.pdf",
            "document_id": "doc-sp",
            "status": "succeeded",
            "stage": "publish",
            "error_category": None,
            "duration_ms": None,
        }
    ]


def test_a_blank_stored_title_is_null(client: TestClient, runs: _Runs) -> None:
    runs.add("doc-blank", "published", 5, title="")

    items = client.get(_URL, params={"status": "succeeded"}).json()["items"]

    assert {item["document_id"]: item["title"] for item in items}["doc-blank"] is None


def test_document_ref_disambiguates_local_files_sharing_a_title(
    monkeypatch: pytest.MonkeyPatch, access: AccessFixture
) -> None:
    """Two local files named ``README.md`` in different folders must keep distinct
    ``document_ref`` values even though their titles collide.
    """
    stored = _Runs()
    stored.add("doc-a-readme", "published", 0, source_item_id="docs/a/README.md", title="README.md")
    stored.add("doc-b-readme", "published", 1, source_item_id="docs/b/README.md", title="README.md")
    world = connection_world([Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")])
    monkeypatch.setattr(api_app, "select_app_service", lambda: (_App(world, stored), "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app, headers=access.headers("acme.ingestor")) as client:
        items = client.get(_URL).json()["items"]

    assert [(item["document_ref"], item["title"]) for item in items] == [
        ("docs/a/README.md", "README.md"),
        ("docs/b/README.md", "README.md"),
    ]


def test_status_outside_the_enum_is_a_422_on_status(client: TestClient) -> None:
    """A status outside the enum answers 422 on the status field."""
    response = client.get(_URL, params={"status": "removed"})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "status"


def test_cursor_walks_the_pages(client: TestClient) -> None:
    """Following next_cursor lists the documents across two pages and ends with no cursor."""
    first = client.get(_URL, params={"limit": 2}).json()
    second = client.get(_URL, params={"limit": 2, "cursor": first["next_cursor"]}).json()

    assert [item["document_id"] for item in first["items"]] == ["doc-a", "doc-b"]
    assert [item["document_id"] for item in second["items"]] == ["doc-c"]
    assert second["next_cursor"] is None


def test_cursor_without_a_utc_offset_is_a_422_on_cursor(client: TestClient) -> None:
    """A cursor whose timestamp has no UTC offset answers 422 on the cursor field."""
    cursor = client.get(_URL, params={"limit": 2}).json()["next_cursor"]

    response = client.get(_URL, params={"limit": 2, "cursor": without_offset(cursor)})

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "cursor"


def test_limit_is_between_1_and_100(client: TestClient) -> None:
    """A limit of 100 is accepted and 101 answers 422."""
    assert client.get(_URL, params={"limit": 100}).status_code == 200
    assert client.get(_URL, params={"limit": 101}).status_code == 422


def test_a_run_of_another_tenant_or_a_missing_run_is_404(client: TestClient) -> None:
    """Another tenant's run and a missing run both answer 404 on the documents and events routes."""
    assert client.get("/v1/admin/ingestions/ing_other/documents").status_code == 404
    assert client.get("/v1/admin/ingestions/missing/documents").status_code == 404
    assert client.get("/v1/admin/ingestions/ing_other/events").status_code == 404


def test_reader_is_forbidden_on_documents_and_events(
    client: TestClient, access: AccessFixture
) -> None:
    """A reader key gets 403 on the documents and events routes."""
    headers = access.headers("acme.reader")

    assert client.get(_URL, headers=headers).status_code == 403
    assert client.get("/v1/admin/ingestions/ing_1/events", headers=headers).status_code == 403
