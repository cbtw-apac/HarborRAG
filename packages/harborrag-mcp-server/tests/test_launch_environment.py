"""The checkout adapter is the only owner of local MCP environment translation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harborrag_mcp_server.configuration.launch import load_launch_environment

_OWNER_ONLY = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "MINIO_ROOT_USER",
    "MINIO_ROOT_PASSWORD",
    "HARBORRAG_SECRETS_ENCRYPTION_KEY",
    "HARBORRAG_SECRETS_ENCRYPTION_KEY_FILE",
)


def _checkout(root: Path) -> None:
    (root / "env").mkdir()
    (root / "env/.env.database").write_text(
        "POSTGRES_USER=owner\nPOSTGRES_PASSWORD=owner-secret\nPOSTGRES_DB=harbor\n"
        "POSTGRES_MCP_PASSWORD=p@ss:/word\n"
        "MINIO_ROOT_USER=object-root\nMINIO_ROOT_PASSWORD=object-root-secret\n"
        "MINIO_MCP_PASSWORD=object-secret\n"
        "QDRANT_HTTP_PORT=7333\n",
        encoding="utf-8",
    )
    (root / "env/.env.models").write_text("HARBORRAG_EMBED_API_KEY=secret\n", encoding="utf-8")
    (root / "env/.env.mcp").write_text(
        "HARBORRAG_MCP_CONFIG_PATH=config/custom-mcp.yaml\n", encoding="utf-8"
    )


def test_checkout_environment_maps_local_backends_and_respects_process_overrides(
    tmp_path: Path,
) -> None:
    _checkout(tmp_path)
    environment = {"HARBORRAG_QDRANT_URL": "https://remote.example/qdrant"}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        "postgresql+asyncpg://harborrag_mcp:p%40ss%3A%2Fword@localhost:5432/harbor"
    )
    assert environment["HARBORRAG_QDRANT_URL"] == "https://remote.example/qdrant"
    assert environment["HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID"] == "harborrag-mcp"
    assert environment["HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY"] == "object-secret"
    assert environment["HARBORRAG_MCP_CONFIG_PATH"] == str(tmp_path / "config/custom-mcp.yaml")
    assert environment["HARBORRAG_MODEL_CONFIG_PATH"] == str(tmp_path / "config/models/models.yaml")


def test_explicit_environment_file_overrides_checkout_file_but_not_process_env(
    tmp_path: Path,
) -> None:
    _checkout(tmp_path)
    extra = tmp_path / "extra.env"
    extra.write_text("POSTGRES_DB=other\nHARBORRAG_EMBED_API_KEY=other-key\n", encoding="utf-8")
    environment = {"HARBORRAG_EMBED_API_KEY": "process-key"}

    load_launch_environment(checkout_root=tmp_path, env_files=[extra], environ=environment)

    assert environment["HARBORRAG_EMBED_API_KEY"] == "process-key"
    assert environment["HARBORRAG_CONTROL_DB_URL"].endswith("/other")


def test_control_db_line_in_the_mcp_file_is_interpolated(tmp_path: Path) -> None:
    _checkout(tmp_path)
    mcp = tmp_path / "env/.env.mcp"
    mcp.write_text(
        mcp.read_text()
        + 'HARBORRAG_CONTROL_DB_URL="postgresql+asyncpg://${POSTGRES_USER}@127.0.0.1:'
        '${POSTGRES_PORT:-5432}/${POSTGRES_DB}"\n',
        encoding="utf-8",
    )
    environment = {"POSTGRES_DB": "process-db"}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        "postgresql+asyncpg://owner@127.0.0.1:5432/process-db"
    )


@pytest.mark.parametrize("from_checkout", [True, False])
def test_owner_credentials_and_the_secrets_key_never_reach_the_server(
    tmp_path: Path, from_checkout: bool
) -> None:
    _checkout(tmp_path)
    database = tmp_path / "env/.env.database"
    database.write_text(
        database.read_text()
        + "HARBORRAG_SECRETS_ENCRYPTION_KEY=stack-key\n"
        + "HARBORRAG_SECRETS_ENCRYPTION_KEY_FILE=/run/secrets/stack-key\n",
        encoding="utf-8",
    )
    environment: dict[str, str] = {}

    load_launch_environment(
        checkout_root=tmp_path if from_checkout else None,
        env_files=[] if from_checkout else [database],
        environ=environment,
    )

    assert environment["POSTGRES_DB"] == "harbor"
    assert [name for name in _OWNER_ONLY if name in environment] == []
    assert [
        name
        for name, value in environment.items()
        if any(secret in value for secret in ("owner-secret", "object-root", "stack-key"))
    ] == []


def test_owner_password_still_fills_in_a_control_db_line(tmp_path: Path) -> None:
    _checkout(tmp_path)
    mcp = tmp_path / "env/.env.mcp"
    mcp.write_text(
        mcp.read_text()
        + 'HARBORRAG_CONTROL_DB_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}'
        '@127.0.0.1:5432/${POSTGRES_DB}"\n',
        encoding="utf-8",
    )
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        "postgresql+asyncpg://owner:owner-secret@127.0.0.1:5432/harbor"
    )
    assert "POSTGRES_PASSWORD" not in environment


def test_launch_leaves_the_callers_own_environment_alone(tmp_path: Path) -> None:
    _checkout(tmp_path)
    environment = {"HARBORRAG_SECRETS_ENCRYPTION_KEY": "process-key"}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_SECRETS_ENCRYPTION_KEY"] == "process-key"


def test_unresolved_control_db_line_names_the_variable_not_secrets(tmp_path: Path) -> None:
    _checkout(tmp_path)
    mcp = tmp_path / "env/.env.mcp"
    mcp.write_text(
        mcp.read_text() + "HARBORRAG_CONTROL_DB_URL=postgresql+asyncpg://${NOPE}@h/d\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="NOPE") as error:
        load_launch_environment(checkout_root=tmp_path, environ={})

    assert "p@ss" not in str(error.value)


def test_invalid_env_line_reports_location_without_secret(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.env"
    invalid.write_text("SECRET=hidden\ninvalid statement hidden-secret\n", encoding="utf-8")
    environment: dict[str, str] = {}

    with pytest.raises(ValueError, match="line 2") as error:
        load_launch_environment(checkout_root=None, env_files=[invalid], environ=environment)

    assert "hidden-secret" not in str(error.value)
    assert environment == {}


def test_checkout_requires_database_settings_for_serving_but_not_catalog_check(
    tmp_path: Path,
) -> None:
    (tmp_path / "env").mkdir()
    (tmp_path / "env/.env.database").write_text("POSTGRES_USER=reader\n", encoding="utf-8")
    (tmp_path / "env/.env.models").write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="POSTGRES_MCP_PASSWORD, POSTGRES_DB"):
        load_launch_environment(checkout_root=tmp_path, environ={})

    load_launch_environment(checkout_root=tmp_path, check=True, environ={})


def test_installed_command_accepts_env_file_without_checkout(tmp_path: Path) -> None:
    defaults = Path(__file__).resolve().parents[1] / "src/harborrag_mcp_server/defaults/mcp.yaml"
    env_file = tmp_path / "reader.env"
    env_file.write_text(f"HARBORRAG_MCP_CONFIG_PATH={defaults}\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "harborrag_mcp_server", "--check", "--env-file", str(env_file)],
        cwd=tmp_path,
        env={key: value for key, value in os.environ.items() if key != "HARBORRAG_MCP_CONFIG_PATH"},
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)) == 11


def test_audit_path_from_env_file_reaches_the_launched_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harborrag_mcp_server.__main__ as cli

    audit_path = tmp_path / "from-env-file" / "audit.jsonl"
    env_file = tmp_path / "mcp.env"
    env_file.write_text(f"HARBORRAG_MCP_AUDIT_PATH={audit_path}\n", encoding="utf-8")
    monkeypatch.delenv("HARBORRAG_MCP_AUDIT_PATH")
    configured = []
    original = cli._configure_registry

    def spy(registry, path):
        configured.append(registry)
        return original(registry, path)

    monkeypatch.setattr(cli, "_configure_registry", spy)

    assert cli.main(["--check", "--env-file", str(env_file)]) == 0

    assert [registry.audit.path for registry in configured] == [audit_path]
