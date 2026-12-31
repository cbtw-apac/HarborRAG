"""The checkout adapter is the only owner of local MCP environment translation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from catalog_support import EXPECTED_READER_TOOLS
from pydantic import ValidationError

from harborrag_mcp_server.configuration.launch import load_launch_environment
from harborrag_runtime.config.settings import RuntimeSettings

if TYPE_CHECKING:
    from harborrag_mcp_server.configuration import McpConfigurationStore
    from harborrag_mcp_server.server import McpServer

pytestmark = pytest.mark.unit

_OWNER_ONLY = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "RUSTFS_ROOT_USER",
    "RUSTFS_ROOT_PASSWORD",
    "HARBORRAG_SECRETS_ENCRYPTION_KEY",
    "HARBORRAG_SECRETS_ENCRYPTION_KEY_FILE",
)


def _checkout(root: Path) -> None:
    """Write a checkout with owner, read-only and model values, and an MCP file."""
    (root / "env").mkdir()
    (root / "env/.env.database").write_text(
        "POSTGRES_USER=owner\nPOSTGRES_PASSWORD=owner-secret\nPOSTGRES_DB=harbor\n"
        "POSTGRES_MCP_PASSWORD=p@ss:/word\nPOSTGRES_SEARCH_PASSWORD=search@pass\n"
        "RUSTFS_ROOT_USER=object-root\nRUSTFS_ROOT_PASSWORD=object-root-secret\n"
        "RUSTFS_MCP_PASSWORD=object-secret\n"
        "QDRANT_HTTP_PORT=7333\n",
        encoding="utf-8",
    )
    (root / "env/.env.models").write_text("HARBORRAG_EMBED_API_KEY=secret\n", encoding="utf-8")
    (root / "env/.env.mcp").write_text(
        "HARBORRAG_MCP_CONFIG_PATH=config/custom-mcp.yaml\n", encoding="utf-8"
    )


@pytest.mark.acl
def test_checkout_environment_maps_local_backends_and_respects_process_overrides(
    tmp_path: Path,
) -> None:
    """A checkout's env files become backend settings; process values win.

    Permissions are read with the ``harborrag_search`` login, which can read the access
    tables, never with the MCP login.

    Kills: a checkout server without ``HARBORRAG_ACCESS_DB_URL``, whose every call would
    answer unavailable, and one that still points at the removed key file.
    """
    _checkout(tmp_path)
    environment = {"HARBORRAG_QDRANT_URL": "https://remote.example/qdrant"}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        "postgresql+asyncpg://harborrag_mcp:p%40ss%3A%2Fword@localhost:5432/harbor"
    )
    assert environment["HARBORRAG_ACCESS_DB_URL"] == (
        "postgresql+asyncpg://harborrag_search:search%40pass@localhost:5432/harbor"
    )
    assert "HARBORRAG_MCP_KEYS_PATH" not in environment
    assert environment["HARBORRAG_QDRANT_URL"] == "https://remote.example/qdrant"
    assert environment["HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID"] == "harborrag-mcp"
    assert environment["HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY"] == "object-secret"
    assert environment["HARBORRAG_MCP_CONFIG_PATH"] == str(tmp_path / "config/custom-mcp.yaml")
    assert environment["HARBORRAG_MODEL_CONFIG_PATH"] == str(tmp_path / "config/models/models.yaml")


def _settings_of(environment: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> RuntimeSettings:
    """Build the settings the server reads from the launched environment alone."""
    for name in tuple(os.environ):
        if name.startswith("HARBORRAG_"):
            monkeypatch.delenv(name)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    return RuntimeSettings()


def test_a_checkout_that_moves_the_qdrant_ports_gives_settings_that_dial_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both published Qdrant ports reach the server's settings, which refuse one without the other.

    Kills: the gRPC port left out of the names the database file may give, or never mapped.
    """
    _checkout(tmp_path)
    database = tmp_path / "env/.env.database"
    database.write_text(
        database.read_text().replace(
            "QDRANT_HTTP_PORT=7333\n", "QDRANT_HTTP_PORT=16333\nQDRANT_GRPC_PORT=16334\n"
        ),
        encoding="utf-8",
    )
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, environ=environment)
    settings = _settings_of(environment, monkeypatch)

    assert settings.qdrant_url == "http://localhost:16333"
    assert settings.qdrant_grpc_port == 16334


@pytest.mark.parametrize("grpc_line", ["QDRANT_GRPC_PORT=6334\n", ""], ids=["published", "absent"])
def test_the_local_grpc_port_is_not_given_to_a_qdrant_of_the_operators_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grpc_line: str
) -> None:
    """A remote Qdrant on another REST port is still refused until its own gRPC port is set.

    Kills: the local stack's gRPC port attached to a remote host, which silences that
    refusal, and a gRPC port made up when the file names none.
    """
    _checkout(tmp_path)
    database = tmp_path / "env/.env.database"
    database.write_text(database.read_text() + grpc_line, encoding="utf-8")
    environment = {"HARBORRAG_QDRANT_URL": "https://qdrant.example:7443"}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert "HARBORRAG_QDRANT_GRPC_PORT" not in environment
    with pytest.raises(ValidationError, match="HARBORRAG_QDRANT_GRPC_PORT"):
        _settings_of(environment, monkeypatch)


def test_explicit_environment_file_overrides_checkout_file_but_not_process_env(
    tmp_path: Path,
) -> None:
    """An ``--env-file`` overrides the checkout files but not the process environment."""
    _checkout(tmp_path)
    extra = tmp_path / "extra.env"
    extra.write_text("POSTGRES_DB=other\nHARBORRAG_EMBED_API_KEY=other-key\n", encoding="utf-8")
    environment = {"HARBORRAG_EMBED_API_KEY": "process-key"}

    load_launch_environment(checkout_root=tmp_path, env_files=[extra], environ=environment)

    assert environment["HARBORRAG_EMBED_API_KEY"] == "process-key"
    assert environment["HARBORRAG_CONTROL_DB_URL"].endswith("/other")


def test_control_db_line_in_the_mcp_file_is_interpolated(tmp_path: Path) -> None:
    """A control database URL in the MCP file is interpolated from the other values."""
    _checkout(tmp_path)
    mcp = tmp_path / "env/.env.mcp"
    line = (
        'HARBORRAG_CONTROL_DB_URL="postgresql+asyncpg://harborrag_mcp@127.0.0.1:'
        '${POSTGRES_PORT:-5432}/${POSTGRES_DB}"\n'
    )
    mcp.write_text(mcp.read_text() + line, encoding="utf-8")
    environment = {"POSTGRES_DB": "process-db"}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        "postgresql+asyncpg://harborrag_mcp@127.0.0.1:5432/process-db"
    )


@pytest.mark.acl
@pytest.mark.parametrize(
    "control_url", ["postgresql+asyncpg://me@elsewhere:5432/mine", "sqlite+aiosqlite:///mine.db"]
)
def test_keys_of_another_control_database_are_not_checked_in_the_local_stack(
    tmp_path: Path, control_url: str
) -> None:
    """With a control database of its own, the server keeps no access login of the local stack.

    Kills: the local login filled in beside it, which refuses every valid key, and a start
    refused because the local stack's search password is missing.
    """
    _checkout(tmp_path)
    database = tmp_path / "env/.env.database"
    database.write_text(
        database.read_text().replace("POSTGRES_SEARCH_PASSWORD=search@pass\n", ""), encoding="utf-8"
    )
    environment = {"HARBORRAG_CONTROL_DB_URL": control_url}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == control_url
    assert "HARBORRAG_ACCESS_DB_URL" not in environment


@pytest.mark.acl
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "postgresql+asyncpg://harborrag_search:pw@127.0.0.1:5432/${POSTGRES_DB}",
            "postgresql+asyncpg://harborrag_search:pw@127.0.0.1:5432/harbor",
        ),
        ("", "postgresql+asyncpg://harborrag_search:search%40pass@localhost:5432/harbor"),
    ],
    ids=["reference", "blank"],
)
def test_access_db_line_in_the_mcp_file_is_interpolated(
    tmp_path: Path, line: str, expected: str
) -> None:
    """Kills: a reference used as the literal password, and a blank line kept as the URL."""
    _checkout(tmp_path)
    mcp = tmp_path / "env/.env.mcp"
    mcp.write_text(mcp.read_text() + f"HARBORRAG_ACCESS_DB_URL={line}\n", encoding="utf-8")
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_ACCESS_DB_URL"] == expected


@pytest.mark.parametrize("from_checkout", [True, False])
def test_owner_credentials_and_the_secrets_key_never_reach_the_server(
    tmp_path: Path, *, from_checkout: bool
) -> None:
    """No env file hands the owner's values over, as the checkout's file or an extra one.

    Mutant killed: only the checkout's own database file filtered, so the same file given
    with ``--env-file`` puts the owner's credentials in the server's environment.
    """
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


def test_an_env_files_own_login_fills_in_its_control_db_line(tmp_path: Path) -> None:
    """A database URL takes the login its own file names, and only the URL is copied.

    The checkout's database file names the owner too, and that one is never used.
    Mutants killed: the login dropped before the URL is resolved, which refuses the start;
    and the login copied into the environment beside the URL.
    """
    _checkout(tmp_path)
    mcp = tmp_path / "env/.env.mcp"
    mcp.write_text(
        mcp.read_text()
        + "POSTGRES_USER=own-login\nPOSTGRES_PASSWORD=own-secret\n"
        + 'HARBORRAG_CONTROL_DB_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}'
        '@127.0.0.1:5432/${POSTGRES_DB}"\n',
        encoding="utf-8",
    )
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        "postgresql+asyncpg://own-login:own-secret@127.0.0.1:5432/harbor"
    )
    assert [name for name in _OWNER_ONLY if name in environment] == []


def test_launch_leaves_the_callers_own_environment_alone(tmp_path: Path) -> None:
    """A secrets key the caller exported stays, because only env files are filtered."""
    _checkout(tmp_path)
    environment = {"HARBORRAG_SECRETS_ENCRYPTION_KEY": "process-key"}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_SECRETS_ENCRYPTION_KEY"] == "process-key"


def test_unresolved_control_db_line_names_the_variable_not_secrets(tmp_path: Path) -> None:
    """An unresolved reference names its variable and quotes no secret."""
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
    """A malformed line is reported by number, without its content, and loads nothing."""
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
    """Serving needs the database settings; ``--check`` does not."""
    (tmp_path / "env").mkdir()
    (tmp_path / "env/.env.database").write_text("POSTGRES_USER=reader\n", encoding="utf-8")
    (tmp_path / "env/.env.models").write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="POSTGRES_MCP_PASSWORD, POSTGRES_DB"):
        load_launch_environment(checkout_root=tmp_path, environ={})

    load_launch_environment(checkout_root=tmp_path, check=True, environ={})


def test_installed_command_accepts_env_file_without_checkout(tmp_path: Path) -> None:
    """The installed command lists the catalog from an env file outside a checkout."""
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
    assert json.loads(result.stdout) == EXPECTED_READER_TOOLS


def test_audit_path_from_env_file_reaches_the_launched_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An audit path set in an env file reaches the registry the CLI configures."""
    import harborrag_mcp_server.__main__ as cli

    audit_path = tmp_path / "from-env-file" / "audit.jsonl"
    env_file = tmp_path / "mcp.env"
    env_file.write_text(f"HARBORRAG_MCP_AUDIT_PATH={audit_path}\n", encoding="utf-8")
    monkeypatch.delenv("HARBORRAG_MCP_AUDIT_PATH")
    configured: list[McpServer] = []
    original = cli._configure_registry

    def spy(registry: McpServer, path: str) -> McpConfigurationStore:
        configured.append(registry)
        return original(registry, path)

    monkeypatch.setattr(cli, "_configure_registry", spy)

    assert cli.main(["--check", "--env-file", str(env_file)]) == 0

    assert [registry.audit.path for registry in configured] == [audit_path]
