"""``GET/PATCH /v1/admin/settings`` and ``GET /v1/admin/settings/schema`` over a migrated SQLite store."""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from app_test_access import KEY_FOR_ROLE, AccessFixture
from app_test_fixtures import MockAppService
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_api_admin_connections import _BODY

from harborrag_adapters.repositories.database.control_plane.config_store import SqlSettingsStore
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.config_store import SettingChange, SettingsLevel, SettingsRegistry
from harborrag_core.domain.project import Project
from harborrag_runtime.application.control_plane.settings_service import SettingsService
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config_store import CachedConfigProvider
from harborrag_runtime.testing.connection_fakes import ConnectionWorld, connection_world

pytestmark = pytest.mark.unit

_URL = "/v1/admin/settings"
_SECRET_VALUE = "s3cr3t-token-value"
_TICKETS = "connection:demo/demo-tickets"
_RAISED_BODY = {**_BODY, "credentials": {**_BODY["credentials"], "api_token": _SECRET_VALUE}}
_ETAG = re.compile(r'^W/"rev-[0-9]+"$')


@dataclass
class _Env:
    client: TestClient
    store: SqlSettingsStore
    plane: ControlPlaneRepositories
    access: AccessFixture

    def headers(self, role: str) -> dict[str, str]:
        return self.access.headers(f"acme.{KEY_FOR_ROLE[role]}", **{"X-Tenant-Id": "acme"})

    def get(self, role: str = "admin", **params: object) -> Response:
        return self.client.get(_URL, params=params, headers=self.headers(role))

    def patch(
        self,
        body: dict[str, Any],
        *,
        if_match: str | None = 'W/"rev-3"',
        role: str = "admin",
        **params: object,
    ) -> Response:
        headers = self.headers(role)
        if if_match is not None:
            headers["If-Match"] = if_match
        return self.client.patch(_URL, json=body, params=params, headers=headers)


class _App(MockAppService):
    def __init__(self, world: ConnectionWorld, service: SettingsService) -> None:
        super().__init__()
        self.connection_service = world.service
        self.settings_service = service


@pytest.fixture
def env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    access: AccessFixture,
    acl_sqlite_template: Path,
) -> Iterator[_Env]:
    """The settings environment: a migrated SQLite control plane with two acme projects."""
    path = shutil.copyfile(acl_sqlite_template, tmp_path / "control.db")
    dsn = f"sqlite+aiosqlite:///{path}"
    engine = create_control_plane_engine(dsn)
    store = SqlSettingsStore(async_sessionmaker(engine, expire_on_commit=False))
    registry = SettingsRegistry.default()
    world = connection_world(
        [
            Project(id="demo", name="DEMO", collection="demo", tenant_id="acme"),
            Project(id="hr", name="HR", collection="hr", tenant_id="acme"),
        ]
    )
    plane = replace(
        world.control_plane, config_store=store, config=CachedConfigProvider(store, registry)
    )
    service = SettingsService(control_plane=lambda: plane, registry=registry)
    app_service = _App(world, service)
    monkeypatch.setattr(api_app, "select_app_service", lambda: (app_service, "test"))
    app = create_fastapi_app(ApiSettings())
    with TestClient(app) as client:
        admin = access.headers("acme.admin", **{"X-Tenant-Id": "acme"})
        for path, body in (
            ("demo/connections/demo-tickets", _RAISED_BODY),
            ("demo/connections/demo-wiki", _BODY),
            ("hr/connections/hr-docs", _BODY),
        ):
            assert (
                client.put(f"/v1/admin/projects/{path}", json=body, headers=admin).status_code
                == 201
            )
        _seed(client, store)
        yield _Env(client, store, plane, access)


def _seed(client: TestClient, store: SqlSettingsStore) -> None:
    portal = client.portal
    assert portal is not None
    for revision, (level, value) in enumerate(
        (("tenant", 512), ("project:demo", 384), (_TICKETS, 256))
    ):
        change = SettingChange(level, "chunking.max_tokens", 1200, value, "next_ingestion")
        portal.call(
            lambda change=change, revision=revision: store.write(
                "acme", [change], expected_revision=revision, source="seed", created_by="system"
            )
        )


def _field(response: Response) -> str:
    return response.json()["error"]["details"][0]["field"]


def test_read_overrides_at_level(env: _Env) -> None:
    """Reading a level without the effective view returns its own overrides, revision and ETag."""
    response = env.get(level="project:demo", effective="false")

    assert response.status_code == 200
    assert response.json() == {
        "level": "project:demo",
        "revision": "rev_3",
        "values": {"chunking.max_tokens": 384},
    }
    assert _ETAG.match(response.headers["ETag"])
    assert response.headers["ETag"] == 'W/"rev-3"'
    assert env.get().json()["level"] == "tenant"


def test_effective_view_and_precedence(env: _Env) -> None:
    """The effective view resolves keys by connection, project, tenant, then default."""

    def values(level: str) -> dict[str, Any]:
        return env.get(level=level, effective="true").json()["values"]

    tickets = values(_TICKETS)
    assert tickets["chunking.max_tokens"] == {"value": 256, "origin": "connection"}
    assert tickets["retrieval.top_k"] == {"value": 5, "origin": "default"}
    assert values("connection:demo/demo-wiki")["chunking.max_tokens"] == {
        "value": 384,
        "origin": "project",
    }
    assert values("connection:hr/hr-docs")["chunking.max_tokens"] == {
        "value": 512,
        "origin": "tenant",
    }


def test_roles_and_no_secret_in_responses(env: _Env) -> None:
    """An editor reads connection settings only, a reader nothing, and no secret is returned."""
    responses = [env.get("editor", level=_TICKETS)]
    forbidden = [
        env.get("editor"),
        env.get("editor", level="project:demo"),
        env.get("reader", level=_TICKETS),
        env.get("reader"),
    ]

    assert responses[0].status_code == 200
    for response in forbidden:
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "forbidden"
    for response in (*responses, *forbidden):
        assert _SECRET_VALUE not in response.text


def test_patch_applies_and_records_actor(env: _Env) -> None:
    """A patch changes the value, reports the change and revision, and a re-read shows it."""
    response = env.patch({"chunking.max_tokens": 300}, level="project:demo")

    assert response.status_code == 200
    assert response.json() == {
        "revision": "rev_4",
        "dry_run": False,
        "changed": [
            {"key": "chunking.max_tokens", "from": 384, "to": 300, "applies": "next_ingestion"}
        ],
    }
    assert response.headers["ETag"] == 'W/"rev-4"'
    reread = env.get(level="project:demo")
    assert reread.json()["values"] == {"chunking.max_tokens": 300}
    assert reread.headers["ETag"] == 'W/"rev-4"'
    logged = env.client.portal.call(lambda: env.store.revision("acme", 4))  # type: ignore[union-attr]
    assert logged is not None
    assert (logged.source, logged.created_by) == ("api", env.access.principal_id("acme.admin"))
    assert (
        env.patch({"chunking.max_tokens": 200}, role="editor", level="project:demo").status_code
        == 403
    )


def test_dry_run_changes_nothing(env: _Env) -> None:
    """A dry-run patch reports the change but leaves the stored values and revision untouched."""
    response = env.patch({"chunking.max_tokens": 300}, level="project:demo", dry_run="true")

    assert response.status_code == 200
    assert response.json()["dry_run"] is True
    assert response.json()["changed"]
    reread = env.get(level="project:demo")
    assert reread.json()["values"] == {"chunking.max_tokens": 384}
    assert reread.headers["ETag"] == 'W/"rev-3"'


def test_null_removes_override(env: _Env) -> None:
    """Patching a key to null removes the override, so the value falls back to the tenant's."""
    response = env.patch({"chunking.max_tokens": None}, level="project:demo")

    assert response.status_code == 200
    assert response.json()["changed"][0]["to"] is None
    effective = env.get(level="project:demo", effective="true").json()["values"]
    assert effective["chunking.max_tokens"] == {"value": 512, "origin": "tenant"}


@pytest.mark.parametrize(
    ("body", "level", "if_match", "field"),
    [
        ({"chunking.max_tokenz": 1}, "project:demo", 'W/"rev-3"', "chunking.max_tokenz"),
        ({"parsing.pdf_parser": "docling"}, "tenant", 'W/"rev-3"', "parsing.pdf_parser"),
        ({"capture.max_pdf_pages": 10}, _TICKETS, 'W/"rev-3"', "capture.max_pdf_pages"),
        ({"chunking.max_tokens": 99999}, "project:demo", 'W/"rev-3"', "chunking.max_tokens"),
        ({"retrieval.top_k": 5}, _TICKETS, 'W/"rev-3"', "retrieval.top_k"),
        ({"chunking.max_tokens": 300}, "project:demo", None, "If-Match"),
        ({"database.url": "postgres://x"}, "tenant", 'W/"rev-3"', "database.url"),
        ({"retrieval.rerank": True}, "tenant", 'W/"rev-3"', "retrieval.rerank"),
        ({"chunking.overlap_tokens": 256}, _TICKETS, 'W/"rev-3"', "chunking.overlap_tokens"),
        ({"capture.file_types": ["exe"]}, _TICKETS, 'W/"rev-3"', "capture.file_types"),
    ],
)
def test_validation_saves_nothing(
    env: _Env, body: dict[str, Any], level: str, if_match: str | None, field: str
) -> None:
    """An invalid patch answers 422 on the offending field and the stored revision does not move."""
    response = env.patch(body, level=level, if_match=if_match)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert _field(response) == field
    assert env.client.portal.call(lambda: env.store.latest_revision("acme")) == 3  # type: ignore[union-attr]


def test_stale_if_match_is_precondition_failed(env: _Env) -> None:
    """A stale or malformed If-Match answers 412 and the stored revision does not move."""
    for if_match in ('W/"rev-2"', "garbage"):
        response = env.patch({"chunking.max_tokens": 300}, level="project:demo", if_match=if_match)

        assert response.status_code == 412
        assert response.json()["error"]["code"] == "precondition_failed"
    assert env.client.portal.call(lambda: env.store.latest_revision("acme")) == 3  # type: ignore[union-attr]


def test_reindex_refused(env: _Env) -> None:
    """A patch needing a reindex answers 409, the reindex flag answers 422, revision unchanged."""
    key = "models.embedding"
    refused = env.patch({key: "prov_openai:text-embedding-3-small"})
    flagged = env.patch({"chunking.max_tokens": 300}, level="project:demo", reindex="true")

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "reindex_required"
    assert flagged.status_code == 422
    assert _field(flagged) == "reindex"
    assert env.client.portal.call(lambda: env.store.latest_revision("acme")) == 3  # type: ignore[union-attr]


def test_level_references(env: _Env) -> None:
    """An unknown level answers 422 reference_not_found, and a malformed one validation_error."""
    missing = env.get(level="project:nope")
    missing_patch = env.patch({"chunking.max_tokens": 300}, level="connection:demo/nope")
    malformed = env.get(level="folder:x")

    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "reference_not_found"
    assert missing.json()["error"]["details"] == {"field": "level"}
    assert missing_patch.status_code == 422
    assert missing_patch.json()["error"]["code"] == "reference_not_found"
    assert malformed.status_code == 422
    assert malformed.json()["error"]["code"] == "validation_error"
    assert _field(malformed) == "level"


def test_if_match_star_uses_current_revision(env: _Env) -> None:
    """If-Match star lets a patch apply against the current revision."""
    response = env.patch({"chunking.max_tokens": 300}, level="project:demo", if_match="*")

    assert response.status_code == 200
    assert response.json()["revision"] == "rev_4"


def test_patch_invalidates_cache(env: _Env) -> None:
    """After a patch the cached effective settings show the new value, not the old one."""
    config = env.plane.config
    assert config is not None
    portal = env.client.portal
    assert portal is not None
    level = SettingsLevel.parse("project:demo")
    assert portal.call(lambda: config.effective("acme", level)).value("chunking.max_tokens") == 384

    assert env.patch({"chunking.max_tokens": 300}, level="project:demo").status_code == 200

    assert portal.call(lambda: config.effective("acme", level)).value("chunking.max_tokens") == 300


def test_schema_lists_registry_by_group(env: _Env) -> None:
    """The schema endpoint lists the settings registry by group for an editor, 403 for a reader."""
    response = env.client.get(f"{_URL}/schema", headers=env.headers("editor"))
    denied = env.client.get(f"{_URL}/schema", headers=env.headers("reader"))

    assert response.status_code == 200
    groups = response.json()["groups"]
    assert [(group["name"], group["title"]) for group in groups] == [
        ("retrieval", "Retrieval"),
        ("capture", "Capture"),
        ("chunking", "Chunking"),
        ("embedding", "Embedding"),
        ("ingestion", "Ingestion"),
        ("models", "Models"),
        ("schedules", "Schedules"),
    ]
    entries = {entry["key"]: entry for group in groups for entry in group["settings"]}
    listed = [entry["key"] for group in groups for entry in group["settings"]]
    assert sorted(listed) == sorted(SettingsRegistry.default().keys())
    assert entries["chunking.max_tokens"] == {
        "key": "chunking.max_tokens",
        "type": "integer",
        "default": 1200,
        "min": 64,
        "max": 4096,
        "levels": ["tenant", "project", "connection"],
        "applies": "next_ingestion",
        "description": entries["chunking.max_tokens"]["description"],
    }
    assert not {"min", "max"} & set(entries["retrieval.rerank"])
    assert entries["models.embedding"]["type"] == "model_ref"
    assert all(entry["description"] for entry in entries.values())
    assert "enum" not in entries["chunking.max_tokens"]
    assert denied.status_code == 403
    assert _SECRET_VALUE not in response.text + denied.text
