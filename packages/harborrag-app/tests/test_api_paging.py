"""Cursor paging and write preconditions shared by every route (Story 2 AC11, AC12)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.domain.project import Project
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.testing.connection_fakes import connection_world

pytestmark = pytest.mark.unit


class _App(MockAppService):
    def __init__(self, projects: int) -> None:
        super().__init__()
        world = connection_world(
            [
                Project(id=f"p{index:02d}", name=f"P{index}", collection="c", tenant_id="DEFAULT")
                for index in range(projects)
            ]
        )
        self.connection_service = world.service
        self.project_service = ProjectService(
            control_plane=lambda: world.control_plane,
            runs=world.service._runs,
            connections=world.service,
        )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, access: AccessFixture) -> Iterator[TestClient]:
    """A test client of the app over a service holding 45 projects."""
    service = _App(projects=45)
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    with TestClient(
        create_fastapi_app(ApiSettings()), headers=access.headers("DEFAULT.admin")
    ) as test_client:
        yield test_client


def test_a_cursor_walk_has_no_repeats_or_gaps(client: TestClient) -> None:
    """Walking 45 projects 20 at a time returns pages of 20, 20 and 5, each project once."""
    pages: list[list[str]] = []
    cursor: str | None = None
    while True:
        params: dict[str, object] = {"limit": 20, **({"cursor": cursor} if cursor else {})}
        body = client.get("/v1/admin/projects", params=params).json()
        pages.append([item["project_id"] for item in body["items"]])
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert [len(page) for page in pages] == [20, 20, 5]
    assert [project for page in pages for project in page] == [f"p{i:02d}" for i in range(45)]


def test_the_default_page_is_twenty(client: TestClient) -> None:
    """A list with no limit returns 20 items."""
    assert len(client.get("/v1/admin/projects").json()["items"]) == 20


@pytest.mark.parametrize("path", ["/v1/admin/projects", "/v1/admin/connections"])
@pytest.mark.parametrize(
    ("params", "field"),
    [({"limit": 0}, "limit"), ({"limit": 101}, "limit"), ({"cursor": "garbage"}, "cursor")],
)
def test_out_of_range_paging_names_its_field(
    client: TestClient, path: str, params: dict[str, object], field: str
) -> None:
    """An out-of-range limit or cursor answers 422 naming only the offending field."""
    response = client.get(path, params=params)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert [item["field"] for item in response.json()["error"]["details"]] == [field]


@pytest.mark.usefixtures("open_chat_routes")
def test_a_garbage_chat_session_cursor_names_its_field(client: TestClient) -> None:
    """A garbage chat-session cursor answers 422 naming the cursor field."""
    response = client.get("/v1/chat/sessions", params={"cursor": "garbage"})

    assert response.status_code == 422
    assert [item["field"] for item in response.json()["error"]["details"]] == ["cursor"]


def test_an_etag_cycle_refuses_a_stale_write(client: TestClient) -> None:
    """A write with the read ETag succeeds once, and a second write with it is stale."""
    etag = client.get("/v1/admin/projects/p01").headers["etag"]
    body = {"project_name": "DEMO runbooks"}

    first = client.put(
        "/v1/admin/projects/p01",
        json={**body, "project_description": "v2"},
        headers={"If-Match": etag},
    )
    stale = client.put(
        "/v1/admin/projects/p01",
        json={**body, "project_description": "v3"},
        headers={"If-Match": etag},
    )

    assert first.status_code == 200
    assert first.headers["etag"] != etag
    assert stale.status_code == 412
    assert stale.json()["error"]["code"] == "precondition_failed"
    assert client.get("/v1/admin/projects/p01").json()["project_description"] == "v2"


@pytest.mark.usefixtures("open_chat_routes")
def test_an_idempotency_key_reused_with_another_body_is_a_validation_error(
    client: TestClient,
) -> None:
    """An Idempotency-Key reused with another body answers 422 on the Idempotency-Key field."""
    key = {"Idempotency-Key": "key-1"}
    first = client.post("/v1/chat/completions", json={"message": "One"}, headers=key)
    reused = client.post("/v1/chat/completions", json={"message": "Two"}, headers=key)

    assert first.status_code == 200
    assert reused.status_code == 422
    assert reused.json()["error"]["code"] == "validation_error"
    assert [item["field"] for item in reused.json()["error"]["details"]] == ["Idempotency-Key"]
