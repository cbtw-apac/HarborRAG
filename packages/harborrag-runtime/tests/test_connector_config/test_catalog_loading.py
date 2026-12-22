from __future__ import annotations

import logging
from pathlib import Path

import pytest

from harborrag_runtime.config import (
    ConnectorConfigurationError,
    connector_fingerprint,
    load_connector_catalog,
)

from .conftest import REPO_ROOT, write_config

pytestmark = pytest.mark.unit


def test_repository_example_is_valid_and_builds_enabled_local_connector(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="harborrag.runtime.config.connectors"):
        catalog = load_connector_catalog(
            REPO_ROOT / "config" / "sources" / "connectors.example.yaml"
        )

    assert catalog.names(enabled_only=True) == ["harborrag-workspace"]
    assert catalog.names() == ["harborrag-workspace"]
    connectors = catalog.build_enabled(environment={"LOCAL_SOURCE_PATH": str(REPO_ROOT / "docs")})
    assert list(connectors) == ["harborrag-workspace"]
    (loaded,) = [
        record
        for record in caplog.records
        if record.__dict__.get("event") == "config.connector_catalog_loaded"
    ]
    assert loaded.__dict__["definitions_count"] == 1
    assert loaded.__dict__["enabled_count"] == 1
    assert loaded.__dict__["config_path"].endswith("connectors.example.yaml")
    assert "dropped_fields" not in loaded.__dict__


def test_repository_runtime_connections_match_the_public_api_contract() -> None:
    catalog = load_connector_catalog(REPO_ROOT / "config" / "sources" / "connectors.yaml")

    assert catalog.names() == [
        "confluence-main",
        "harborrag-workspace",
        "jira-main",
        "sharepoint-main",
    ]
    assert {name: catalog.get(name).provider for name in catalog.names()} == {
        "confluence-main": "confluence",
        "harborrag-workspace": "local",
        "jira-main": "jira",
        "sharepoint-main": "sharepoint",
    }


def _local_connections_reading_hidden_files(path: Path) -> list[str]:
    """Name the local connections of a connector file that scan hidden files and folders."""
    catalog = load_connector_catalog(path)
    local = [name for name in catalog.names() if catalog.get(name).provider == "local"]
    assert local, f"{path.name} holds no local connection"
    return [name for name in local if catalog.get(name).settings.get("include_hidden", False)]


@pytest.mark.parametrize("name", ["connectors.yaml", "connectors.example.yaml"])
def test_shipped_local_connections_skip_hidden_files(name: str, tmp_path: Path) -> None:
    """No shipped local connection reads hidden folders, which hold files not to publish.

    The access-control test corpus is one, under the folder these connections scan. Mutant
    killed: ``include_hidden: true`` in a shipped file, as in the copy made here.
    """
    shipped = REPO_ROOT / "config" / "sources" / name
    flipped = tmp_path / name
    flipped.write_text(
        shipped.read_text(encoding="utf-8").replace(
            "include_hidden: false", "include_hidden: true"
        ),
        encoding="utf-8",
    )

    assert _local_connections_reading_hidden_files(shipped) == []
    assert _local_connections_reading_hidden_files(flipped) == ["harborrag-workspace"]


def test_unknown_connector_error_lists_configured_ids() -> None:
    catalog = load_connector_catalog(REPO_ROOT / "config" / "sources" / "connectors.yaml")

    with pytest.raises(ConnectorConfigurationError) as captured:
        catalog.get("jira")

    message = str(captured.value)
    assert "Unknown configured connector: 'jira'" in message
    assert "harborrag-workspace" in message
    assert "jira-main" in message


def test_environment_mapped_source_path_is_deployment_path_independent() -> None:
    catalog = load_connector_catalog(REPO_ROOT / "config" / "sources" / "connectors.yaml")
    definition = catalog.get("harborrag-workspace")

    host = connector_fingerprint(
        catalog_version=catalog.version,
        definition=definition,
        environment={"LOCAL_SOURCE_PATH": "docs"},
    )
    worker = connector_fingerprint(
        catalog_version=catalog.version,
        definition=definition,
        environment={"LOCAL_SOURCE_PATH": "/data/sources"},
    )

    assert host == worker


def test_loads_named_connectors_and_builds_file_relative_local_source(
    tmp_path: Path,
) -> None:
    source = tmp_path / "docs"
    source.mkdir()
    (source / "readme.md").write_text("hello", encoding="utf-8")
    config_path = write_config(
        tmp_path,
        """
        version: 1
        connectors:
          local-docs:
            provider: filesystem
            settings:
              source_path: ../docs
              allowed_extensions: [md]
          later-github:
            provider: github
            enabled: false
            settings:
              owner: example
              repo: docs
            secrets:
              token_env: GITHUB_TOKEN
        """,
    )

    catalog = load_connector_catalog(config_path)

    assert catalog.version == 1
    assert catalog.names() == ["later-github", "local-docs"]
    assert catalog.names(enabled_only=True) == ["local-docs"]
    connectors = catalog.build_enabled(environment={})
    local = connectors["local-docs"].provider
    assert local.config.source_path == source.resolve()
    assert local.config.allowed_extensions == {".md"}


def test_build_refuses_disabled_connector_by_name(tmp_path: Path) -> None:
    config_path = write_config(
        tmp_path,
        """
        version: 1
        connectors:
          later-github:
            provider: github
            enabled: false
            settings:
              owner: example
              repo: docs
            secrets:
              token_env: GITHUB_TOKEN
        """,
    )

    catalog = load_connector_catalog(config_path)

    with pytest.raises(ConnectorConfigurationError, match="disabled"):
        catalog.build("later-github", environment={"GITHUB_TOKEN": "unused"})
    with pytest.raises(ConnectorConfigurationError, match="disabled"):
        catalog.get("later-github").build(environment={"GITHUB_TOKEN": "unused"})


def test_environment_local_source_resolves_from_process_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "docs"
    source.mkdir()
    config_path = write_config(
        tmp_path,
        """
        version: 1
        connectors:
          local-docs:
            provider: local
            environment:
              source_path: TEST_LOCAL_SOURCE_PATH
        """,
    )
    monkeypatch.chdir(tmp_path)

    connector = load_connector_catalog(config_path).build(
        "local-docs",
        environment={"TEST_LOCAL_SOURCE_PATH": "./docs"},
    )

    assert connector.provider.config.source_path == source.resolve()


def test_override_source_path_resolves_from_config_directory_not_process_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    config_path = write_config(
        tmp_path,
        """
        version: 1
        connectors:
          local-docs:
            provider: local
            environment:
              source_path: TEST_LOCAL_SOURCE_PATH
        """,
    )
    source = config_path.parent / "override-docs"
    source.mkdir()
    monkeypatch.chdir(other_cwd)

    connector = load_connector_catalog(config_path).build(
        "local-docs",
        environment={"TEST_LOCAL_SOURCE_PATH": "/env/should/not/be/used"},
        overrides={"source_path": "override-docs"},
    )

    assert connector.provider.config.source_path == source.resolve()
