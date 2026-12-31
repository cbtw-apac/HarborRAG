"""First import and startup refresh of environment-backed connections."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from harborrag_core.contracts.errors import HarborConflictError
from harborrag_core.domain.connection import Connection, ConnectionBuilder, ConnectionPutOutcome
from harborrag_core.domain.project import Project
from harborrag_core.domain.settings import WorkspaceSettings
from harborrag_core.ingestion.run_contracts import SourceSubmission
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
    FakeProjectRepository,
    FakeSettingsRepository,
)
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey
from harborrag_runtime.composition import CompositionRoot
from harborrag_runtime.config.connectors.importing import (
    IMPORT_MARKER_KEY,
    ConnectionImportService,
    import_connectors_once,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.execution.source_submission import prepare_source_submission
from harborrag_runtime.ingestion.connections import ConnectionResolver, SourceLabelResolver
from harborrag_runtime.testing.connection_fakes import JIRA_WRITE, connection_world

from .conftest import REPO_ROOT

pytestmark = pytest.mark.unit

_LEGACY = """
version: 1
connectors:
  jira-main:
    provider: jira
    environment:
      base_url: JIRA_BASE_URL
    settings:
      project_keys: [ENG]
      requests_per_minute: 600
    secrets:
      token_env: JIRA_TOKEN
      email_env: JIRA_EMAIL
  Wiki.Main:
    provider: confluence
    project_id: wiki
    settings:
      base_url: https://your-company.atlassian.net/wiki
      space_key: ENG
    secrets:
      token_env: CONFLUENCE_TOKEN
      email_env: CONFLUENCE_EMAIL
  retired:
    provider: github
    enabled: false
    settings:
      owner: example-org
      repo: old
  broken:
    provider: jira
    environment:
      base_url: MISSING_BASE_URL
    secrets:
      token_env: JIRA_TOKEN
"""
_MAPPED_JIRA = """
connectors:
  jira-main:
    provider: jira
    environment:
      base_url: JIRA_BASE_URL
      project_keys: JIRA_PROJECT_KEY
    secrets:
      token_env: JIRA_TOKEN
      email_env: JIRA_EMAIL
"""
_ENVIRONMENT = {
    "JIRA_BASE_URL": "https://your-company.atlassian.net",
    "JIRA_EMAIL": "bot@example.com",
    "CONFLUENCE_EMAIL": "bot@example.com",
}


class _CountingConnections(FakeConnectionRepository):
    """Fake connection repository that counts writes."""

    writes: int = 0

    async def put(
        self, connection: Connection, **kwargs: bool | int | None
    ) -> tuple[Connection, ConnectionPutOutcome]:
        """Count the write, then store it."""
        type(self).writes += 1
        return await super().put(connection, **kwargs)


type _Stores = tuple[FakeProjectRepository, _CountingConnections]


@pytest.fixture
def stores() -> _Stores:
    """Empty project and connection stores whose writes are counted from zero."""
    _CountingConnections.writes = 0
    return FakeProjectRepository(), _CountingConnections()


def _service(stores: _Stores) -> ConnectionImportService:
    projects, connections = stores
    return ConnectionImportService(projects=projects, connections=connections, environ=_ENVIRONMENT)


@pytest.mark.asyncio
async def test_plan_lists_every_change_and_writes_nothing(stores: _Stores) -> None:
    """A plan lists every entry's change and its projects, and writes nothing."""
    plan = await _service(stores).plan(_LEGACY, tenant_id="DEFAULT")

    actions = {change.source_key: change.action for change in plan.changes}
    assert actions == {
        "jira-main": "create",
        "Wiki.Main": "create",
        "retired": "skip",
        "broken": "create",
    }
    broken = next(change for change in plan.changes if change.source_key == "broken")
    assert broken.reason is not None and "MISSING_BASE_URL" in broken.reason
    assert broken.connection is not None and broken.connection.status == "error"
    assert plan.projects_to_create == ("default", "wiki")
    assert _CountingConnections.writes == 0
    assert stores[0].projects == {}


@pytest.mark.asyncio
async def test_legacy_entries_keep_their_key_secrets_and_tuning(stores: _Stores) -> None:
    """An imported entry keeps its source key, secret references, settings and tuning."""
    service = _service(stores)
    await service.apply(await service.plan(_LEGACY, tenant_id="DEFAULT"))
    connections = stores[1]

    jira = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    wiki = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="Wiki.Main")

    assert jira is not None and wiki is not None
    assert (jira.project_id, jira.connection_id) == ("default", "jira-main")
    assert jira.credentials["api_token"]["secret_ref"] == "env:JIRA_TOKEN"
    assert jira.credentials["api_token"]["last4"] is None
    assert jira.credentials["email"] == "bot@example.com"
    assert jira.config == {"project_keys": ["ENG"]}
    assert jira.tuning == {"requests_per_minute": 600}
    assert (wiki.project_id, wiki.connection_id) == ("wiki", "wiki-main")
    assert await stores[0].get("wiki", tenant_ids=None) is not None


@pytest.mark.asyncio
async def test_applying_the_example_file_twice_writes_once(
    stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Applying the shipped example file a second time finds nothing to change."""
    source = tmp_path / "docs"
    source.mkdir()
    example = (REPO_ROOT / "config" / "sources" / "connectors.example.yaml").read_text(
        encoding="utf-8"
    )
    projects, connections = stores
    service = ConnectionImportService(
        projects=projects, connections=connections, environ={"LOCAL_SOURCE_PATH": str(source)}
    )

    first = await service.plan(example, tenant_id="DEFAULT", base_directory=REPO_ROOT / "config")
    await service.apply(first)
    rows = dict(connections.connections)
    second = await service.plan(example, tenant_id="DEFAULT", base_directory=REPO_ROOT / "config")
    result = await service.apply(second)

    assert first.summary() == {"create": 1}
    assert second.summary() == {"unchanged": 1}
    assert (result.created, result.updated) == (0, 0)
    assert connections.connections == rows
    assert _CountingConnections.writes == 1


@pytest.mark.asyncio
async def test_an_imported_entry_ingests_under_its_old_key(stores: _Stores) -> None:
    """A run of an imported entry keeps the entry's old key as its connection name."""
    service = _service(stores)
    await service.apply(await service.plan(_LEGACY, tenant_id="DEFAULT"))
    projects, connections = stores
    resolved = await ConnectionResolver(
        connections,
        FakeConnectionRevisionRepository(),
        labels=SourceLabelResolver(connections, projects),
    ).resolve(tenant_id="DEFAULT", source_key="jira-main")

    prepared = prepare_source_submission(
        RuntimeSettings(),
        SourceSubmission(task_id="t", tenant_id="DEFAULT", connector_name="jira-main"),
        connection=resolved,
    )

    assert (prepared.connector_name, prepared.connection_id) == ("jira-main", "jira-main")


@pytest.mark.asyncio
async def test_first_start_imports_once_and_never_reads_the_file_again(tmp_path: Path) -> None:
    """The first start imports the file and records it, so later starts never read it."""
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    projects, connections = FakeProjectRepository(), FakeConnectionRepository()
    settings = FakeSettingsRepository(WorkspaceSettings(tenant_id="DEFAULT"))

    first = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=projects,
        connections=connections,
        settings=settings,
        environ=_ENVIRONMENT,
    )
    path.write_text("not: [valid", encoding="utf-8")
    second = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=projects,
        connections=connections,
        settings=settings,
        environ=_ENVIRONMENT,
    )

    assert first is not None and len(first.writes) == 3
    assert second is None
    marker = (await settings.get()).data[IMPORT_MARKER_KEY]
    assert marker["status"] == "done"
    assert (marker["created"], marker["skipped"], marker["errors"]) == (3, 1, 1)
    broken = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="broken")
    assert broken is not None and broken.status == "error"
    assert broken.status_detail == {
        "errors": [
            {
                "field": "credentials.base_url",
                "issue": "environment variable MISSING_BASE_URL is not set",
            },
            {"field": "credentials.base_url", "issue": "required"},
            {"field": "credentials.email", "issue": "required"},
        ]
    }


@pytest.mark.asyncio
async def test_first_start_import_skips_installs_that_already_have_data(tmp_path: Path) -> None:
    """An install that holds projects, or has no file, imports nothing and records nothing."""
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    projects = FakeProjectRepository(
        {
            "a": Project(id="a", name="A", collection="a", tenant_id="t1"),
            "b": Project(id="b", name="B", collection="b", tenant_id="t2"),
        }
    )
    settings = FakeSettingsRepository(WorkspaceSettings(tenant_id="DEFAULT"))

    skipped = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=projects,
        connections=FakeConnectionRepository(),
        settings=settings,
        environ=_ENVIRONMENT,
    )
    missing = await import_connectors_once(
        tmp_path / "absent.yaml",
        tenant_id="DEFAULT",
        projects=FakeProjectRepository(),
        connections=FakeConnectionRepository(),
        settings=settings,
    )

    assert skipped is None and missing is None
    assert IMPORT_MARKER_KEY not in (await settings.get()).data


@pytest.mark.asyncio
async def test_first_start_import_skips_an_install_with_carried_over_rows(
    tmp_path: Path,
) -> None:
    """An install that already holds connections imports nothing over them."""
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    projects = FakeProjectRepository(
        {"demo": Project(id="demo", name="DEMO", collection="demo", tenant_id="DEFAULT")}
    )
    connections = FakeConnectionRepository()
    migrated = (
        ConnectionBuilder.for_new(tenant_id="DEFAULT", project_id="demo", connection_id="tickets")
        .source_type("jira")
        .build()
    )
    await connections.put(migrated)
    settings = FakeSettingsRepository(WorkspaceSettings(tenant_id="DEFAULT"))

    plan = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=projects,
        connections=connections,
        settings=settings,
        environ=_ENVIRONMENT,
    )

    assert plan is None
    stored, _ = await connections.list(tenant_ids=None)
    assert [connection.source_key for connection in stored] == [migrated.source_key]


@pytest.mark.asyncio
async def test_a_cloud_entry_missing_its_email_is_kept_with_the_api_token_method(
    stores: _Stores,
) -> None:
    """A cloud entry without its email is kept in error, with the API token method."""
    projects, connections = stores
    importer = ConnectionImportService(
        projects=projects,
        connections=connections,
        environ={"JIRA_BASE_URL": "https://your-company.atlassian.net"},
    )

    plan = await importer.plan(_LEGACY, tenant_id="DEFAULT")

    for source_key in ("jira-main", "Wiki.Main"):
        change = next(change for change in plan.changes if change.source_key == source_key)
        assert change.connection is not None and change.connection.status == "error"
        assert change.connection.credentials["method"] == "api_token"
        assert change.reason is not None and "credentials.email" in change.reason


@pytest.mark.asyncio
async def test_an_entry_that_cannot_become_a_connection_does_not_stop_the_others(
    stores: _Stores,
) -> None:
    """An entry that cannot become a connection is marked invalid and the rest still plan."""
    legacy = (
        _LEGACY + "  jira prod:\n    provider: jira\n    settings:\n      project_keys: [OPS]\n"
    )
    export = {
        "connections": [
            {
                "source_type": "github",
                "source_key": "bad-ref",
                "credentials": {"method": "pat", "token": {"secret_ref": "nope"}},
                "config": {"owner": "o", "repo": "r"},
            },
            {
                "source_type": "github",
                "source_key": "public-repo",
                "credentials": {"method": "none"},
                "config": {"owner": "o", "repo": "r"},
            },
        ]
    }

    legacy_plan = await _service(stores).plan(legacy, tenant_id="DEFAULT")
    export_plan = await _service(stores).plan(export, tenant_id="DEFAULT")

    legacy_actions = {change.source_key: change.action for change in legacy_plan.changes}
    export_actions = {change.source_key: change.action for change in export_plan.changes}
    assert legacy_actions["jira prod"] == "invalid"
    assert legacy_actions["jira-main"] == "create"
    assert export_actions == {"bad-ref": "invalid", "public-repo": "create"}
    bad = next(change for change in export_plan.changes if change.source_key == "bad-ref")
    assert bad.reason is not None and "secret_ref must start with" in bad.reason


@pytest.mark.asyncio
async def test_an_interrupted_first_start_import_resumes(tmp_path: Path) -> None:
    """An import that stopped part way resumes, finding the rows it wrote unchanged."""
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    projects, connections = FakeProjectRepository(), FakeConnectionRepository()
    settings = FakeSettingsRepository(
        WorkspaceSettings(tenant_id="DEFAULT", data={IMPORT_MARKER_KEY: {"status": "running"}})
    )
    service = ConnectionImportService(
        projects=projects, connections=connections, environ=_ENVIRONMENT
    )
    plan = await service.plan(_LEGACY, tenant_id="DEFAULT")
    first_write = plan.writes[0]
    await projects.create(
        Project(id="default", name="Default", collection="default", tenant_id="DEFAULT")
    )
    assert first_write.connection is not None
    await connections.put(first_write.connection)

    resumed = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=projects,
        connections=connections,
        settings=settings,
        environ=_ENVIRONMENT,
    )

    assert resumed is not None
    actions = {change.source_key: change.action for change in resumed.changes}
    assert actions[first_write.source_key] == "unchanged"
    assert (await settings.get()).data[IMPORT_MARKER_KEY]["status"] == "done"
    stored, _ = await connections.list(tenant_ids=None)
    assert len(stored) == 3


_LOCAL = """
version: 1
connectors:
  docs:
    provider: local
    environment:
      source_path: MISSING_SOURCE_PATH
    settings:
      allowed_extensions: [md, pdf]
      excluded_extensions: []
"""


@pytest.mark.asyncio
async def test_an_entry_kept_with_errors_stores_its_collections_as_json_lists(
    stores: _Stores,
) -> None:
    """An entry kept in error stores its list settings as JSON lists."""
    plan = await _service(stores).plan(_LOCAL, tenant_id="DEFAULT")

    (change,) = plan.writes
    assert change.connection is not None and change.connection.status == "error"
    config = change.connection.config
    assert json.loads(json.dumps(config)) == config
    assert sorted(config["allowed_extensions"]) == ["md", "pdf"]
    assert config["excluded_extensions"] == []


@pytest.mark.asyncio
async def test_first_start_import_skips_an_install_that_has_a_project(tmp_path: Path) -> None:
    """An install with a project but no connection imports nothing and records nothing."""
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    made = Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")
    projects, connections = FakeProjectRepository({"demo": made}), FakeConnectionRepository()
    settings = FakeSettingsRepository(WorkspaceSettings(tenant_id="DEFAULT"))

    plan = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=projects,
        connections=connections,
        settings=settings,
        environ=_ENVIRONMENT,
    )

    assert plan is None
    assert [project.id for project in await projects.list(tenant_ids=None)] == ["demo"]
    assert await connections.list(tenant_ids=None) == ([], None)
    assert IMPORT_MARKER_KEY not in (await settings.get()).data


@pytest.mark.asyncio
async def test_first_start_imports_into_the_configured_tenant(tmp_path: Path) -> None:
    """The first-start import creates every project and connection in the configured tenant."""
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    projects, connections = FakeProjectRepository(), FakeConnectionRepository()
    settings = FakeSettingsRepository(WorkspaceSettings(tenant_id="DEFAULT"))

    plan = await import_connectors_once(
        path,
        tenant_id="acme",
        projects=projects,
        connections=connections,
        settings=settings,
        environ=_ENVIRONMENT,
    )

    assert plan is not None
    stored, _ = await connections.list(tenant_ids=None)
    assert {connection.tenant_id for connection in stored} == {"acme"}
    assert {project.tenant_id for project in await projects.list(tenant_ids=None)} == {"acme"}


class _SecondWriteFails(FakeConnectionRepository):
    """A connection store that accepts one write, then fails."""

    async def put(
        self, connection: Connection, **kwargs: bool | int | None
    ) -> tuple[Connection, ConnectionPutOutcome]:
        """Store the first write and fail every later one."""
        if len(self.connections) >= 1:
            raise RuntimeError("database down")
        return await super().put(connection, **kwargs)


@pytest.mark.asyncio
async def test_a_failed_first_start_import_is_recorded_and_never_retried(
    tmp_path: Path,
) -> None:
    """A failed import is recorded with its error type and never tried again."""
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    projects, connections = FakeProjectRepository(), _SecondWriteFails()
    settings = FakeSettingsRepository(WorkspaceSettings(tenant_id="DEFAULT"))

    with pytest.raises(RuntimeError, match="database down"):
        await import_connectors_once(
            path,
            tenant_id="DEFAULT",
            projects=projects,
            connections=connections,
            settings=settings,
            environ=_ENVIRONMENT,
        )

    again = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=projects,
        connections=connections,
        settings=settings,
        environ=_ENVIRONMENT,
    )

    assert again is None
    stored, _ = await connections.list(tenant_ids=None)
    holding = {connection.project_id for connection in stored}
    assert {project.id for project in await projects.list(tenant_ids=None)} == holding
    marker = (await settings.get()).data[IMPORT_MARKER_KEY]
    assert (marker["status"], marker["error"]) == ("failed", "RuntimeError")


class _RacedConnections(FakeConnectionRepository):
    """A connection store where another process already wrote ``jira-main``."""

    async def put(
        self, connection: Connection, **kwargs: bool | int | None
    ) -> tuple[Connection, ConnectionPutOutcome]:
        """Refuse ``jira-main`` as already used and store every other write."""
        if connection.source_key == "jira-main":
            raise HarborConflictError("source_key is already used in this tenant")
        return await super().put(connection, **kwargs)


@pytest.mark.asyncio
async def test_a_row_another_process_wrote_first_does_not_fail_the_import() -> None:
    """A row another process wrote first is skipped and the import carries on."""
    projects, connections = FakeProjectRepository(), _RacedConnections()
    service = ConnectionImportService(
        projects=projects, connections=connections, environ=_ENVIRONMENT
    )

    result = await service.apply(await service.plan(_LEGACY, tenant_id="DEFAULT"))

    assert result.created == 2
    assert await connections.get_by_source_key(tenant_id="DEFAULT", source_key="broken")


@pytest.mark.asyncio
async def test_a_project_another_process_created_first_does_not_fail_the_import(
    stores: _Stores,
) -> None:
    """An API and a worker of a fresh install import the same file at the same time.

    Kills the mutant that lets the second create fail the import: the whole file is then
    recorded as failed and never read again.
    """
    projects, connections = stores
    plan = await _service(stores).plan(_LEGACY, tenant_id="DEFAULT")
    await projects.create(
        Project(id="default", name="Default", collection="default", tenant_id="DEFAULT")
    )

    result = await _service(stores).apply(plan)

    assert result.created == 3
    assert await connections.get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")


@pytest.mark.asyncio
async def test_a_project_id_of_another_tenant_fails_the_import(stores: _Stores) -> None:
    """The entries of that project cannot be written, so the import must not look done.

    Kills the mutant that takes every taken ID for a project of this tenant.
    """
    projects, connections = stores
    await projects.create(
        Project(id="default", name="Default", collection="default", tenant_id="other")
    )
    plan = await _service(stores).plan(_LEGACY, tenant_id="DEFAULT")

    with pytest.raises(HarborConflictError):
        await _service(stores).apply(plan)

    assert connections.connections == {}


@pytest.mark.asyncio
async def test_an_entry_that_would_revive_a_deleted_connection_as_another_type_is_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An entry the repository refuses to revive is skipped and logged with its field, not fatal.

    A deleted connection of another ``source_type`` holds ``jira-main``'s ID, so its
    write is refused with ``HarborImmutableFieldError``. Kills the mutant that narrows
    the importer's ``except`` to leave that refusal uncaught: the whole import then fails.
    """
    projects, connections = FakeProjectRepository(), FakeConnectionRepository()
    service = ConnectionImportService(
        projects=projects, connections=connections, environ=_ENVIRONMENT
    )
    plan = await service.plan(_LEGACY, tenant_id="DEFAULT")
    jira_main = next(change for change in plan.writes if change.source_key == "jira-main")
    assert jira_main.connection is not None
    await connections.put(replace(jira_main.connection, source_type="confluence", status="deleted"))

    with caplog.at_level(logging.INFO):
        result = await service.apply(plan)

    messages = [record.getMessage() for record in caplog.records]
    skipped = [m for m in messages if "connection_import_immutable_field" in m]
    assert result.created == 2
    assert len(skipped) == 1
    assert "connection_id=jira-main" in skipped[0] and "field_code=source_type" in skipped[0]
    assert not any("connection_import_connection_exists" in m for m in messages)
    assert await connections.get_by_source_key(tenant_id="DEFAULT", source_key="broken")


@pytest.mark.asyncio
async def test_refresh_environment_updates_imported_connections_only(
    stores: _Stores, tmp_path: Path
) -> None:
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    service = _service(stores)
    await service.apply(await service.plan(_LEGACY, tenant_id="DEFAULT"))
    projects, connections = stores
    env = {
        **_ENVIRONMENT,
        "JIRA_EMAIL": "new@acme.com",
        "CONFLUENCE_EMAIL": "other@acme.com",
    }
    importer = ConnectionImportService(projects=projects, connections=connections, environ=env)
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 2
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 0
    jira = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert jira.credentials["email"] == env["JIRA_EMAIL"]
    assert jira.credentials["base_url"] == env["JIRA_BASE_URL"]
    assert jira.credentials["api_token"]["secret_ref"] == "env:JIRA_TOKEN"
    assert jira.config == {"project_keys": ["ENG"]}
    wiki = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="Wiki.Main")
    assert wiki.credentials["email"] == env["CONFLUENCE_EMAIL"]
    await connections.put(ConnectionBuilder.from_existing(jira).actor("editor").build())
    env["JIRA_EMAIL"] = "changed@acme.com"
    del env["CONFLUENCE_EMAIL"]
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 0


@pytest.mark.asyncio
async def test_refresh_refuses_to_retarget_imported_token(stores: _Stores, tmp_path: Path) -> None:
    path = tmp_path / "connectors.yaml"
    path.write_text(_LEGACY, encoding="utf-8")
    service = _service(stores)
    await service.apply(await service.plan(_LEGACY, tenant_id="DEFAULT"))
    projects, connections = stores
    env = {**_ENVIRONMENT, "JIRA_BASE_URL": "https://new.atlassian.net"}
    importer = ConnectionImportService(projects=projects, connections=connections, environ=env)
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 0
    jira = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert jira.credentials["base_url"] == _ENVIRONMENT["JIRA_BASE_URL"]
    assert jira.version == 1


async def _import_mapped_jira(
    stores: tuple[FakeProjectRepository, FakeConnectionRepository], path: Path, env: dict[str, str]
) -> ConnectionImportService:
    path.write_text(_MAPPED_JIRA, encoding="utf-8")
    importer = ConnectionImportService(projects=stores[0], connections=stores[1], environ=env)
    await importer.apply(await importer.plan(_MAPPED_JIRA, tenant_id="DEFAULT"))
    return importer


@pytest.mark.asyncio
async def test_refresh_preserves_auth_alert_when_project_changes(
    stores: _Stores, tmp_path: Path
) -> None:
    path = tmp_path / "connectors.yaml"
    env = {**_ENVIRONMENT, "JIRA_PROJECT_KEY": "ENG"}
    importer = await _import_mapped_jira(stores, path, env)
    connections = stores[1]
    detail = {"reason": "token rejected"}
    await connections.set_status(
        tenant_id="DEFAULT", source_key="jira-main", status="needs_reauth", detail=detail
    )
    env["JIRA_PROJECT_KEY"] = "OPS"
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 1
    jira = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert jira.config["project_keys"] == ["OPS"]
    assert (jira.status, jira.status_detail) == ("needs_reauth", detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", ["", "   ", ",", " , , "])
async def test_refresh_never_removes_a_project_filter(
    stores: _Stores, tmp_path: Path, empty: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "connectors.yaml"
    env = {**_ENVIRONMENT, "JIRA_PROJECT_KEY": "ENG"}
    importer = await _import_mapped_jira(stores, path, env)
    env.update(JIRA_PROJECT_KEY=empty, JIRA_EMAIL="updated@acme.com")
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 0
    assert "config.connector_refresh_incomplete source_key=jira-main" in caplog.text
    assert env["JIRA_EMAIL"] not in caplog.text
    jira = await stores[1].get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert jira.config["project_keys"] == ["ENG"]
    assert jira.version == 1


@pytest.mark.asyncio
async def test_initial_empty_scope_can_recover_with_explicit_project_keys(
    stores: _Stores, tmp_path: Path
) -> None:
    path = tmp_path / "connectors.yaml"
    env = {**_ENVIRONMENT, "JIRA_PROJECT_KEY": " , "}
    importer = await _import_mapped_jira(stores, path, env)
    jira = await stores[1].get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert jira.status == "error"
    env["JIRA_PROJECT_KEY"] = "ENG"
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 1
    jira = await stores[1].get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert (jira.status, jira.config["project_keys"]) == ("active", ["ENG"])


@pytest.mark.asyncio
async def test_refresh_skips_an_entry_reassigned_to_another_project(
    stores: _Stores, tmp_path: Path
) -> None:
    path = tmp_path / "connectors.yaml"
    env = {**_ENVIRONMENT, "JIRA_PROJECT_KEY": "ENG"}
    importer = await _import_mapped_jira(stores, path, env)
    path.write_text(
        _MAPPED_JIRA.replace("provider: jira", "provider: jira\n    project_id: other"),
        encoding="utf-8",
    )
    env["JIRA_PROJECT_KEY"] = "OPS"
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 0
    jira = await stores[1].get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert (jira.project_id, jira.config["project_keys"], jira.version) == ("default", ["ENG"], 1)


@pytest.mark.asyncio
async def test_refresh_normalizes_before_comparison_and_keeps_secret_metadata(
    stores: _Stores, tmp_path: Path
) -> None:
    path = tmp_path / "connectors.yaml"
    env = {**_ENVIRONMENT, "JIRA_PROJECT_KEY": "ENG", "JIRA_EMAIL": " bot@acme.com "}
    importer = await _import_mapped_jira(stores, path, env)
    original = await stores[1].get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 0
    env.update(JIRA_EMAIL=" new@acme.com ", JIRA_BASE_URL=f"{_ENVIRONMENT['JIRA_BASE_URL']}/")
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 1
    updated = await stores[1].get_by_source_key(tenant_id="DEFAULT", source_key="jira-main")
    assert updated.credentials == {**original.credentials, "email": "new@acme.com"}
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 0


@pytest.mark.asyncio
async def test_missing_endpoint_requires_an_explicit_credential_write(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "connectors.yaml"
    world = connection_world([])
    plane = world.control_plane
    env = {"JIRA_PROJECT_KEY": "ENG", "JIRA_EMAIL": "bot@acme.com"}
    importer = ConnectionImportService(
        projects=plane.projects, connections=plane.connections, environ=env
    )
    path.write_text(_MAPPED_JIRA, encoding="utf-8")
    await importer.apply(await importer.plan(_MAPPED_JIRA, tenant_id="acme"))
    env["JIRA_BASE_URL"] = str(JIRA_WRITE.credentials["base_url"])
    assert await importer.refresh_environment(path, tenant_id="acme") == 0
    assert "connections update default/jira-main" in caplog.text
    assert env["JIRA_EMAIL"] not in caplog.text
    assert env["JIRA_BASE_URL"] not in caplog.text
    key = ConnectionKey(tenant_id="acme", project_id="default", connection_id="jira-main")
    await world.service.put(
        key, JIRA_WRITE, actor="operator", origin="operator", expected_version=1
    )
    saved = await plane.connections.get_by_source_key(tenant_id="acme", source_key="jira-main")
    assert saved is not None and saved.status == "active"
    assert saved.credentials["base_url"] == env["JIRA_BASE_URL"]
    assert await importer.refresh_environment(path, tenant_id="acme") == 0


class _DamagedRowStore(FakeConnectionRepository):
    """One unreadable database row followed by a healthy connection."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[str] = []
        self.damaged = False

    async def get_by_source_key(self, *, tenant_id: str, source_key: str) -> Connection | None:
        self.reads.append(source_key)
        if self.damaged and source_key == "jira-main":
            raise ValueError("sensitive validation detail")
        return await super().get_by_source_key(tenant_id=tenant_id, source_key=source_key)


@pytest.mark.asyncio
async def test_refresh_isolates_bad_rows_and_skips_unmapped_and_disabled_entries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "connectors.yaml"
    path.write_text(
        _LEGACY + "  static:\n    provider: local\n    settings:\n      source_path: /data\n",
        encoding="utf-8",
    )
    connections = _DamagedRowStore()
    env = dict(_ENVIRONMENT)
    importer = ConnectionImportService(
        projects=FakeProjectRepository(), connections=connections, environ=env
    )
    await importer.apply(await importer.plan(_LEGACY, tenant_id="DEFAULT"))
    connections.damaged = True
    connections.reads.clear()
    env["CONFLUENCE_EMAIL"] = "new@acme.com"
    assert await importer.refresh_environment(path, tenant_id="DEFAULT") == 1
    assert connections.reads == ["jira-main", "Wiki.Main", "broken"]
    assert "sensitive validation detail" not in caplog.text
    saved = await connections.get_by_source_key(tenant_id="DEFAULT", source_key="Wiki.Main")
    assert saved is not None and saved.credentials["email"] == env["CONFLUENCE_EMAIL"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_api_startup_refresh_respects_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    path = tmp_path / "connectors.yaml"
    path.write_text(_MAPPED_JIRA, encoding="utf-8")
    for key, value in _ENVIRONMENT.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("JIRA_PROJECT_KEY", "ENG")
    plane = connection_world([]).control_plane
    settings = RuntimeSettings(
        tenant_id="acme", connector_config_path=path, refresh_connector_environment=enabled
    )
    service = AppService(CompositionRoot(control_plane=plane, mode="test"), settings=settings)
    assert await service.import_connectors_once() == 1
    monkeypatch.setenv("JIRA_PROJECT_KEY", "OPS, QA")
    assert await service.import_connectors_once() == int(enabled)
    jira = await plane.connections.get_by_source_key(tenant_id="acme", source_key="jira-main")
    assert jira is not None
    assert jira.config["project_keys"] == (["OPS", "QA"] if enabled else ["ENG"])
