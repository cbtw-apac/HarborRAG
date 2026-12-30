"""The checkout server connects with its read-only accounts, never the owner's."""

from __future__ import annotations

from pathlib import Path

import pytest

import harborrag_mcp_server.__main__ as cli
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_mcp_server.configuration.launch import (
    ACCESS_DATABASE_ROLE,
    READER_DATABASE_ROLE,
    READER_OBJECT_STORE_USER,
    load_launch_environment,
)
from harborrag_mcp_server.preflight import describe_startup_failure
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = pytest.mark.unit

REPOSITORY = Path(__file__).resolve().parents[3]
ROLE_MIGRATION = (
    "packages/harborrag-adapters/src/harborrag_adapters/repositories/database/control_plane/"
    "alembic/versions/0051_mcp_reader_grants.py"
)
OWNER_SECRETS = ("owner-secret", "object-root-secret")
SECRETS_KEY_VARIABLE = "HARBORRAG_SECRETS_ENCRYPTION_KEY"  # noqa: S105 - a variable name
SECRETS_KEY = "secrets-key-secret"  # noqa: S105 - a synthetic test value
OWNER_NAMES = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "RUSTFS_ROOT_USER",
    "RUSTFS_ROOT_PASSWORD",
    SECRETS_KEY_VARIABLE,
)
API_KEY_VARIABLE = "HARBORRAG_MCP_API_KEY"
FILE_KEY = "file-supplied-key"


def _checkout(root: Path, database: str) -> None:
    """Write a checkout whose database env file holds ``database``."""
    (root / "env").mkdir()
    (root / "env/.env.database").write_text(database, encoding="utf-8")
    (root / "env/.env.models").write_text("", encoding="utf-8")


def _owner_and_reader_values() -> str:
    """The database env file of a stack whose read-only passwords are set."""
    return (
        "POSTGRES_USER=owner\nPOSTGRES_PASSWORD=owner-secret\nPOSTGRES_DB=harbor\n"
        "POSTGRES_MCP_PASSWORD=reader-secret\nPOSTGRES_SEARCH_PASSWORD=search-secret\n"
        "RUSTFS_ROOT_USER=object-root\nRUSTFS_ROOT_PASSWORD=object-root-secret\n"
        "RUSTFS_MCP_PASSWORD=object-reader-secret\n"
    )


@pytest.mark.acl
def test_checkout_server_connects_with_the_read_only_accounts_only(tmp_path: Path) -> None:
    """The control, access and object store settings name the read-only accounts.

    Kills: a checkout server that reads permissions with the owner login or with the MCP
    login, which cannot read the access tables.
    """
    _checkout(
        tmp_path,
        _owner_and_reader_values()
        + 'HARBORRAG_CONTROL_DB_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}'
        '@127.0.0.1:5432/${POSTGRES_DB}"\n',
    )
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        f"postgresql+asyncpg://{READER_DATABASE_ROLE}:reader-secret@localhost:5432/harbor"
    )
    assert environment["HARBORRAG_ACCESS_DB_URL"] == (
        f"postgresql+asyncpg://{ACCESS_DATABASE_ROLE}:search-secret@localhost:5432/harbor"
    )
    assert environment["HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID"] == READER_OBJECT_STORE_USER
    assert environment["HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY"] == "object-reader-secret"
    connection_settings = (
        environment["HARBORRAG_CONTROL_DB_URL"],
        environment["HARBORRAG_ACCESS_DB_URL"],
        environment["HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID"],
        environment["HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY"],
    )
    for secret in OWNER_SECRETS:
        assert all(secret not in value for value in connection_settings)


@pytest.mark.acl
@pytest.mark.parametrize(
    ("missing", "message"),
    (
        ("POSTGRES_MCP_PASSWORD=reader-secret\n", "database configuration is missing"),
        (
            "POSTGRES_SEARCH_PASSWORD=search-secret\n",
            "database configuration is missing: POSTGRES_SEARCH_PASSWORD",
        ),
        ("RUSTFS_MCP_PASSWORD=object-reader-secret\n", "object store configuration is missing"),
    ),
)
def test_checkout_server_refuses_to_fall_back_to_owner_accounts(
    tmp_path: Path, missing: str, message: str
) -> None:
    """A missing read-only password stops serving and names the step that sets it.

    Kills: a checkout server that serves without the search login's password, so every
    call would answer unavailable, or that falls back to an owner account.
    """
    _checkout(tmp_path, _owner_and_reader_values().replace(missing, ""))

    with pytest.raises(ValueError, match=message) as error:
        load_launch_environment(checkout_root=tmp_path, environ={})

    assert "mcp-access" in str(error.value)
    assert all(secret not in str(error.value) for secret in OWNER_SECRETS)


def test_catalog_check_needs_no_read_only_accounts(tmp_path: Path) -> None:
    """``--check`` opens no database, so it needs no read-only password."""
    _checkout(tmp_path, "POSTGRES_USER=owner\nPOSTGRES_PASSWORD=owner-secret\n")
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, check=True, environ=environment)

    assert "HARBORRAG_CONTROL_DB_URL" not in environment
    assert "HARBORRAG_ACCESS_DB_URL" not in environment
    assert "HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY" not in environment


@pytest.mark.acl
def test_checkout_server_never_gets_the_owner_credentials_or_the_secrets_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No owner or root credential and no secrets key reaches the environment or settings.

    Kills: a loader that passes every name of ``env/.env.database`` through, which gives the
    MCP process the Postgres owner and RustFS root passwords and loads the secrets key into
    ``RuntimeSettings``.
    """
    _checkout(tmp_path, _owner_and_reader_values() + f"{SECRETS_KEY_VARIABLE}={SECRETS_KEY}\n")
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, environ=environment)
    with monkeypatch.context() as process:
        process.delenv(SECRETS_KEY_VARIABLE, raising=False)
        process.delenv(f"{SECRETS_KEY_VARIABLE}_FILE", raising=False)
        for name, value in environment.items():
            process.setenv(name, value)
        settings = RuntimeSettings()

    assert [name for name in OWNER_NAMES if name in environment] == []
    secrets = (*OWNER_SECRETS, SECRETS_KEY)
    assert all(secret not in value for value in environment.values() for secret in secrets)
    assert settings.secrets_encryption_key is None


@pytest.mark.acl
@pytest.mark.parametrize("prefix", ["RUSTFS", "MINIO"])
def test_no_env_file_gives_the_server_the_object_store_root_login(
    tmp_path: Path, prefix: str
) -> None:
    """Both spellings of the root login stay out, also from a file the server reads whole.

    Kills: a withheld list with only the current names, which hands the server the root login
    of an env file written for MinIO and never cleaned up.
    """
    root_login = f"{prefix}_ROOT_USER=object-root\n{prefix}_ROOT_PASSWORD=object-root-secret\n"
    _checkout(tmp_path, _owner_and_reader_values() + root_login)
    (tmp_path / "env/.env.mcp").write_text(root_login, encoding="utf-8")
    extra = tmp_path / "extra.env"
    extra.write_text(root_login, encoding="utf-8")
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, env_files=(extra,), environ=environment)

    assert [name for name in environment if "_ROOT_" in name] == []
    assert "object-root-secret" not in environment.values()


@pytest.mark.acl
def test_checkout_server_gets_the_database_name_and_ports_it_reads(tmp_path: Path) -> None:
    """Every name the server takes from the database file reaches the setting it builds.

    Kills: an allow-list that drops a name the server reads, such as a published port, which
    points the server at a default port, or a read-only password, which stops serving.
    """
    _checkout(
        tmp_path,
        _owner_and_reader_values()
        + "POSTGRES_PORT=6543\nRUSTFS_API_PORT=9100\nQDRANT_HTTP_PORT=7333\n"
        "QDRANT_GRPC_PORT=7334\nFALKORDB_PORT=7379\n",
    )
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, environ=environment)

    assert environment["HARBORRAG_CONTROL_DB_URL"] == (
        f"postgresql+asyncpg://{READER_DATABASE_ROLE}:reader-secret@localhost:6543/harbor"
    )
    assert environment["HARBORRAG_ACCESS_DB_URL"] == (
        f"postgresql+asyncpg://{ACCESS_DATABASE_ROLE}:search-secret@localhost:6543/harbor"
    )
    assert environment["HARBORRAG_OBJECT_STORE_ENDPOINT_URL"] == "http://localhost:9100"
    assert environment["HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY"] == "object-reader-secret"
    assert environment["HARBORRAG_QDRANT_URL"] == "http://localhost:7333"
    assert environment["HARBORRAG_QDRANT_GRPC_PORT"] == "7334"
    assert environment["HARBORRAG_FALKORDB_PORT"] == "7379"


@pytest.mark.acl
def test_control_db_line_cannot_reference_the_owner_credentials(tmp_path: Path) -> None:
    """A control database line in ``env/.env.mcp`` cannot build an owner URL.

    The owner's names never leave the database file, so their references stay unset. The
    error names them and quotes no value.

    Kills: references resolved against the whole database file, which lets one line of an
    env file hand the server the Postgres owner's password.
    """
    _checkout(tmp_path, _owner_and_reader_values())
    (tmp_path / "env/.env.mcp").write_text(
        'HARBORRAG_CONTROL_DB_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}'
        '@127.0.0.1:5432/${POSTGRES_DB}"\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="POSTGRES_USER, POSTGRES_PASSWORD") as error:
        load_launch_environment(checkout_root=tmp_path, environ={})

    assert all(secret not in str(error.value) for secret in OWNER_SECRETS)


@pytest.mark.acl
@pytest.mark.parametrize("spelling", ["relative", "symlink"])
def test_the_database_file_named_again_still_gives_no_owner_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """``--env-file`` pointing at the checkout's database file opens no way around the filter.

    Kills: the two paths compared as written, which lets the owner's credentials in.
    """
    _checkout(tmp_path, _owner_and_reader_values())
    monkeypatch.chdir(tmp_path)
    again = Path("env/.env.database")
    if spelling == "symlink":
        again = tmp_path / "linked.env"
        again.symlink_to(tmp_path / "env/.env.database")
    environment: dict[str, str] = {}

    load_launch_environment(checkout_root=tmp_path, env_files=[again], environ=environment)

    assert "POSTGRES_PASSWORD" not in environment
    assert all(secret not in value for value in environment.values() for secret in OWNER_SECRETS)


@pytest.mark.acl
@pytest.mark.parametrize(("transport", "expected"), [("http", None), ("stdio", FILE_KEY)])
def test_http_run_ignores_a_stdio_key_from_an_env_file(
    tmp_path: Path, transport: str, expected: str | None
) -> None:
    """An HTTP run takes no ``HARBORRAG_MCP_API_KEY`` from an env file, and stdio is unchanged.

    The key is written both in ``env/.env.mcp`` and in an ``--env-file``. The HTTP server never
    reads it, so only the environment shows whether it was loaded.

    Kills: a loader that copies a key written into an env file into an HTTP server's
    environment, and one that drops it on stdio as well.
    """
    _checkout(tmp_path, _owner_and_reader_values())
    (tmp_path / "env/.env.mcp").write_text(f"{API_KEY_VARIABLE}={FILE_KEY}\n", encoding="utf-8")
    extra = tmp_path / "extra.env"
    extra.write_text(f"{API_KEY_VARIABLE}={FILE_KEY}\n", encoding="utf-8")
    environment: dict[str, str] = {}

    load_launch_environment(
        checkout_root=tmp_path, env_files=[extra], transport=transport, environ=environment
    )

    assert environment.get(API_KEY_VARIABLE) == expected


@pytest.mark.acl
@pytest.mark.parametrize(
    ("flags", "expected"),
    [(("--http",), "http"), (("--transport", "http"), "http"), ((), "stdio")],
)
def test_launch_tells_the_loader_its_transport_before_it_reads_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...], expected: str
) -> None:
    """The launch passes the transport that ``--http`` or ``--transport`` selects to the loader.

    Kills: a launch that resolves ``--http`` only after the env files are read, so an HTTP
    run started with ``--http`` still takes a stdio key from a file.
    """
    seen: list[str] = []

    def record(*, transport: str, **options: object) -> None:
        del options
        seen.append(transport)

    monkeypatch.setattr(cli, "load_launch_environment", record)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HARBORRAG_MCP_CONFIG_PATH", raising=False)
    monkeypatch.setenv("HARBORRAG_MCP_AUDIT_PATH", str(tmp_path / "audit.jsonl"))

    assert cli.main([*flags, "--check"]) == 0

    assert seen == [expected]


def test_compose_server_gets_the_same_read_only_accounts_as_the_checkout() -> None:
    """The Compose server uses the same read-only accounts as a checkout server."""
    compose = (REPOSITORY / "deploy/compose/docker-compose.mcp.yml").read_text(encoding="utf-8")
    role_migration = (REPOSITORY / ROLE_MIGRATION).read_text(encoding="utf-8")
    password_step = (REPOSITORY / "scripts/deployment/dev.sh").read_text(encoding="utf-8")
    rustfs_script = (REPOSITORY / "scripts/deployment/common/mcp-rustfs-user.sh").read_text(
        encoding="utf-8"
    )

    assert f"postgresql+asyncpg://{READER_DATABASE_ROLE}:${{POSTGRES_MCP_PASSWORD:?" in compose
    assert f"HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID: {READER_OBJECT_STORE_USER}\n" in compose
    assert "${RUSTFS_MCP_PASSWORD:?" in compose
    for owner_value in (
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "RUSTFS_ROOT_USER",
        "RUSTFS_ROOT_PASSWORD",
    ):
        assert owner_value not in compose
    assert f"CREATE ROLE {READER_DATABASE_ROLE} NOLOGIN" in role_migration
    assert f"ALTER ROLE {READER_DATABASE_ROLE} LOGIN PASSWORD" in password_step
    assert f"admin user add harborrag {READER_OBJECT_STORE_USER} --secret-from-env" in rustfs_script


class InvalidPasswordError(Exception):
    """Stands in for the driver error a refused database login raises."""


def test_startup_failure_names_a_refused_login_without_its_message() -> None:
    """A refused login is named by its error class, never by the driver's message."""
    try:
        try:
            raise InvalidPasswordError('password authentication failed for user "harborrag_mcp"')
        except InvalidPasswordError as refused:
            raise HarborUnavailableError("settings store is unreachable") from refused
    except HarborUnavailableError as error:
        description = describe_startup_failure(error)

    assert description == (
        "HarborUnavailableError: settings store is unreachable (cause: InvalidPasswordError)"
    )


def test_startup_failure_survives_a_cause_chain_that_loops() -> None:
    """A cause chain that loops back on itself still gives one description."""
    first, second = RuntimeError("first"), ValueError("second")
    first.__cause__, second.__cause__ = second, first

    assert describe_startup_failure(first) == "RuntimeError: first (cause: ValueError)"
