"""Regression checks for the local Temporal development topology."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEV_SCRIPT = ROOT / "scripts/deployment/dev.sh"
TEMPORAL_COMPOSE = ROOT / "deploy/compose/docker-compose.temporal.yml"


def test_worker_source_mount_comes_from_the_connector_environment() -> None:
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")
    script = DEV_SCRIPT.read_text(encoding="utf-8")
    temporal_env_example = (ROOT / "env-example/.env.temporal.example").read_text(encoding="utf-8")

    assert "HARBORRAG_LOCAL_SOURCE_MOUNT" not in temporal
    assert "HARBORRAG_LOCAL_SOURCE_MOUNT" not in temporal_env_example
    assert "HARBORRAG_TEMPORAL_API_KEY=" in temporal_env_example
    assert "${HARBORRAG_LOCAL_SOURCE_DIR:-" in temporal
    assert "LOCAL_SOURCE_PATH: /data/sources" in temporal
    assert "s/^LOCAL_SOURCE_PATH=//p" in script
    assert "export HARBORRAG_LOCAL_SOURCE_DIR" in script


def test_worker_config_paths_are_absolute_container_paths() -> None:
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")
    dockerfile = (ROOT / "deploy/docker/Dockerfile.temporal-worker").read_text(encoding="utf-8")

    assert "WORKDIR /var/lib/harborrag" in dockerfile
    assert "COPY config ./config" in dockerfile
    for name in ("TEMPORAL", "CONNECTOR", "PARSER", "MODEL", "GRAPH_BUILD"):
        variable = f"HARBORRAG_{name}_CONFIG_PATH"
        assert (
            f"ENV {variable}=/app/config/" in dockerfile or f"{variable}=/app/config/" in dockerfile
        )
        assert f"{variable}: /app/config/" in temporal
        assert f"${{{variable}:-" not in temporal


def test_api_and_worker_mount_the_same_config_directory() -> None:
    api = (ROOT / "deploy/compose/docker-compose.yml").read_text(encoding="utf-8")
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")
    dockerfile = (ROOT / "deploy/docker/Dockerfile.temporal-worker").read_text(encoding="utf-8")

    assert "../../config:/app/config:ro" in api
    assert "../../config:/app/config:ro" in temporal
    assert "../../config/temporal.yaml:/app/config/temporal.yaml:ro" not in temporal
    assert "COPY config ./config" in dockerfile


def test_api_and_worker_pin_the_executable_graph_build_policy() -> None:
    api = (ROOT / "deploy/compose/docker-compose.yml").read_text(encoding="utf-8")
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")

    expected = "HARBORRAG_GRAPH_BUILD_CONFIG_PATH: /app/config/graph/build.yaml"
    assert expected in api
    assert expected in temporal
    assert (ROOT / "config/graph/build.yaml").is_file()


def test_temporal_secret_is_explicitly_scoped_to_api_and_worker() -> None:
    api = (ROOT / "deploy/compose/docker-compose.yml").read_text(encoding="utf-8")
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")

    interpolation = 'HARBORRAG_TEMPORAL_API_KEY: "${HARBORRAG_TEMPORAL_API_KEY:-}"'
    assert interpolation in api
    assert interpolation in temporal


def test_temporal_compose_mounts_its_required_dynamic_config() -> None:
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")
    dynamic_config = ROOT / "deploy/temporal/dynamicconfig/development-sql.yaml"
    dynamic_config_text = dynamic_config.read_text(encoding="utf-8")

    assert "DYNAMIC_CONFIG_FILE_PATH: config/dynamicconfig/development-sql.yaml" in temporal
    assert "../temporal/dynamicconfig:/etc/temporal/config/dynamicconfig:ro" in temporal
    assert dynamic_config.is_file()
    # Without this, native PauseWorkflowExecution/UnpauseWorkflowExecution fail
    # as UNIMPLEMENTED and the Temporal UI never leaves RUNNING for paused runs.
    assert "frontend.WorkflowPauseEnabled:" in dynamic_config_text
    assert "namespace: harborrag" in dynamic_config_text


def test_worker_image_installs_durable_artifact_adapters() -> None:
    runtime_project = (ROOT / "packages/harborrag-runtime/pyproject.toml").read_text(
        encoding="utf-8"
    )
    dockerfile = (ROOT / "deploy/docker/Dockerfile.temporal-worker").read_text(encoding="utf-8")

    adapter_extras = (
        "chunking,chunking-code,control-plane,falkordb,langfuse,llm,opentelemetry,parsers,"
        "postgres,qdrant,redis,s3,tables"
    )
    release_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    assert f"harborrag-adapters[{adapter_extras}]=={release_version}" in runtime_project
    assert f"harborrag-adapters[{adapter_extras}]'" in dockerfile


def test_temporal_and_worker_subcommands_have_separate_ownership() -> None:
    script = DEV_SCRIPT.read_text(encoding="utf-8")
    temporal_function = script.split("start_temporal() {", 1)[1].split("start_worker() {", 1)[0]
    worker_function = script.split("start_worker() {", 1)[1].split("start_api() {", 1)[0]

    assert "--profile worker" not in temporal_function
    assert "temporal-worker" not in temporal_function
    assert "--profile worker" in worker_function
    assert "--no-deps" in worker_function
    assert "temporal-worker" in worker_function
    assert worker_function.index("start_page_reader") < worker_function.index(
        "temporal_compose --profile worker up"
    )


def test_starting_the_worker_starts_the_page_reader_it_sends_pdfs_to() -> None:
    compose = yaml.safe_load(TEMPORAL_COMPOSE.read_text(encoding="utf-8"))
    parsers = yaml.safe_load((ROOT / "config/ingestion/parsers.yaml").read_text(encoding="utf-8"))
    script = DEV_SCRIPT.read_text(encoding="utf-8")
    page_reader = script.split("start_page_reader() {", 1)[1].split("\n}", 1)[0]

    reader = compose["services"]["page-reader"]
    engine = parsers["parsers"]["pdf"]["engines"][0]["settings"]

    assert "http://page-reader:8080/read" in engine["url"]
    assert reader["profiles"] == compose["services"]["temporal-worker"]["profiles"] == ["worker"]
    assert reader["ports"] == ["127.0.0.1:${HARBORRAG_PAGE_READER_PORT:-8090}:8080"]
    assert "--no-deps page-reader" in page_reader


def test_server_only_temporal_does_not_interpolate_worker_encryption_secret() -> None:
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")
    script = DEV_SCRIPT.read_text(encoding="utf-8")
    temporal_function = script.split("start_temporal() {", 1)[1].split("start_worker() {", 1)[0]
    worker_function = script.split("start_worker() {", 1)[1].split("start_api() {", 1)[0]
    api_function = script.split("start_api() {", 1)[1].split("stop_stack() {", 1)[0]
    # The `up)` arm closes with a `;;` indented exactly one case level. Anchor
    # to the line start: a nested case arm (--device) ends with a deeper-
    # indented `;;` that still contains eight spaces, and an unanchored split
    # would truncate the arm before its body.
    up_body = script.split("    up)", 1)[1]
    up_function = re.split(r"^ {8};;$", up_body, maxsplit=1, flags=re.MULTILINE)[0]

    assert 'HARBORRAG_SECRETS_ENCRYPTION_KEY: "${HARBORRAG_SECRETS_ENCRYPTION_KEY:-}"' in temporal
    assert "HARBORRAG_SECRETS_ENCRYPTION_KEY:?" not in temporal
    assert "require_control_plane_encryption_key" not in temporal_function
    assert "require_control_plane_encryption_key" in worker_function
    assert "require_control_plane_encryption_key" in api_function
    assert up_function.index("bootstrap_environment") < up_function.index("start_data")


def test_temporal_startup_and_dependents_require_cluster_health() -> None:
    temporal = TEMPORAL_COMPOSE.read_text(encoding="utf-8")
    script = DEV_SCRIPT.read_text(encoding="utf-8")
    require_function = script.split("require_temporal_server() {", 1)[1].split(
        "data_compose() {", 1
    )[0]
    temporal_function = script.split("start_temporal() {", 1)[1].split("start_worker() {", 1)[0]

    assert "temporal operator cluster health" in temporal
    assert "Temporal did not become healthy" in temporal
    assert "condition: service_completed_successfully" in temporal
    assert "run --rm --no-deps temporal-namespace" in require_function
    assert "ps --status running" not in require_function
    assert "up --detach temporal-schema temporal" in temporal_function
    assert "require_temporal_server" in temporal_function
    assert "up --detach temporal-namespace temporal-ui" in temporal_function


def test_worker_keeps_sharepoint_sign_in_in_a_volume_it_owns() -> None:
    """Device-code tokens rotate on use, so the worker needs its own writable copy."""

    compose = (ROOT / "deploy/compose/docker-compose.temporal.yml").read_text(encoding="utf-8")
    token_dir = "/var/lib/harborrag/.harborrag/sharepoint"

    assert f"harborrag_sharepoint_tokens:{token_dir}" in compose
    assert "name: harborrag-sharepoint-tokens" in compose
    # A named volume copies ownership from the image path on first use; without the
    # directory it would be created root-owned and the non-root worker could not write.
    for dockerfile in ("Dockerfile.temporal-worker", "Dockerfile.temporal-worker.gpu"):
        text = (ROOT / "deploy/docker" / dockerfile).read_text(encoding="utf-8")
        assert token_dir in text.split("chown -R harborrag:harborrag", 1)[0]
