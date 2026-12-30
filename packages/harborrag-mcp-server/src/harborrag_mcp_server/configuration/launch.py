"""Checkout environment adapter for the MCP command.

Installed deployments provide HARBORRAG_* settings directly. The checkout wrapper uses
this adapter to read local Compose env files as data, never as shell code, without
duplicating backend defaults in Bash. Only ``DATABASE_FILE_NAMES`` leave
``env/.env.database``, and no env file gives the server the Postgres owner or RustFS root
credentials or the secrets key. An HTTP run never takes the stdio key from an env file.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping, Sequence, Set
from pathlib import Path
from typing import Literal

from harborrag_runtime.config.checkout import (
    CONTROL_DB_URL,
    OWNER_PASSWORD,
    OWNER_USER,
    SECRETS_ENCRYPTION_KEY,
    control_db_url_from_compose,
    missing_control_db_values,
    read_compose_env_file,
    resolve_compose_references,
)

READER_DATABASE_ROLE = "harborrag_mcp"
"""The read-only login the server reads the control database with."""
READER_DATABASE_PASSWORD = "POSTGRES_MCP_PASSWORD"  # noqa: S105 - a variable name, not a value
"""The database file value that holds the ``harborrag_mcp`` login's password."""
ACCESS_DATABASE_ROLE = "harborrag_search"
"""The read-only login permission lookups use; the MCP login cannot read the access tables."""
ACCESS_DATABASE_PASSWORD = "POSTGRES_SEARCH_PASSWORD"  # noqa: S105 - a variable name, not a value
"""The database file value that holds the ``harborrag_search`` login's password."""
ACCESS_DB_URL = "HARBORRAG_ACCESS_DB_URL"
"""The setting that points permission lookups at the access login."""
READER_OBJECT_STORE_USER = "harborrag-mcp"
"""The read-only RustFS user the server reads artifacts with."""
READER_OBJECT_STORE_PASSWORD = "RUSTFS_MCP_PASSWORD"  # noqa: S105 - a variable name, not a value
"""The database file value that holds the ``harborrag-mcp`` user's secret key."""
API_KEY_VARIABLE = "HARBORRAG_MCP_API_KEY"
"""The HarborRAG key a stdio server acts with; an MCP client sets it in the server's env."""
DATABASE_FILE_NAMES: frozenset[str] = frozenset(
    {
        "POSTGRES_DB",
        "POSTGRES_PORT",
        READER_DATABASE_PASSWORD,
        ACCESS_DATABASE_PASSWORD,
        READER_OBJECT_STORE_PASSWORD,
        "RUSTFS_API_PORT",
        "QDRANT_HTTP_PORT",
        "QDRANT_GRPC_PORT",
        "FALKORDB_PORT",
    }
)
"""The only names the checkout's database env file gives the server.

They are the database name, the read-only logins' passwords and the host ports the backend
addresses are built from. Every other line stays out, including the Postgres owner and
RustFS root credentials, the secrets key and the owner's control database URL. A
``${NAME}`` reference in another file cannot reach those lines either.
"""
_ACCESS_HINT = "; 'scripts/deployment/dev.sh mcp-access' sets the MCP passwords"
_OBJECT_STORE_SECRET = "HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY"  # noqa: S105 - a setting name
_WITHHELD = (
    OWNER_USER,
    OWNER_PASSWORD,
    "RUSTFS_ROOT_USER",
    "RUSTFS_ROOT_PASSWORD",
    "MINIO_ROOT_USER",
    "MINIO_ROOT_PASSWORD",
    SECRETS_ENCRYPTION_KEY,
    f"{SECRETS_ENCRYPTION_KEY}_FILE",
)
"""The owner-only values no env file may give the server, whichever file names them.

The ``MINIO_*`` pair is the object store's root login under its names before 2.1.0, which an
upgraded env file may still hold.
"""


def _from_root(root: Path, value: str) -> Path:
    """Return the path ``value`` names, relative ones taken from ``root``."""
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def _set_default(environ: MutableMapping[str, str], name: str, value: str | None) -> None:
    """Set ``name`` to ``value`` unless it is set already or ``value`` is ``None``."""
    if value is not None and name not in environ:
        environ[name] = value


def _set_login_url(
    environ: MutableMapping[str, str],
    variable: str,
    *,
    role: str,
    password_name: str,
    check: bool,
) -> None:
    """Point the database URL ``variable`` at the read-only login ``role``, unless one is set.

    The role's name goes under a key no env file can set, so a file cannot swap the login.

    Args:
        environ: The merged launch values; the URL is added to them.
        variable: The database URL setting to fill.
        role: The read-only login the URL names.
        password_name: The env file value that holds the login's password.
        check: Whether this is a catalog check, which needs no database.

    Raises:
        ValueError: Serving, and the password or the database name is missing.
    """
    if variable in environ:
        return
    role_key = f"{role} role"
    values = {**environ, role_key: role}
    names = {"user_name": role_key, "password_name": password_name}
    missing = missing_control_db_values(values, **names)
    if missing and not check:
        raise ValueError(
            "Checkout database configuration is missing: " + ", ".join(missing) + _ACCESS_HINT
        )
    if not missing:
        environ[variable] = control_db_url_from_compose(values, **names)


def _set_reader_database(environ: MutableMapping[str, str], *, check: bool) -> None:
    """Point the control-database URL at the read-only MCP role, unless one is set.

    Args:
        environ: The merged launch values; the URL is added to them.
        check: Whether this is a catalog check, which needs no database.

    Raises:
        ValueError: Serving, and the password or the database name is missing.
    """
    _set_login_url(
        environ,
        CONTROL_DB_URL,
        role=READER_DATABASE_ROLE,
        password_name=READER_DATABASE_PASSWORD,
        check=check,
    )


def _set_access_database(environ: MutableMapping[str, str], *, check: bool) -> None:
    """Point the access-database URL at the read-only search login, unless one is set.

    Without it, every permission lookup would run on the MCP login, which cannot read the
    access tables, and every call would answer unavailable.

    Args:
        environ: The merged launch values; the URL is added to them.
        check: Whether this is a catalog check, which needs no database.

    Raises:
        ValueError: Serving, and the password or the database name is missing.
    """
    _set_login_url(
        environ,
        ACCESS_DB_URL,
        role=ACCESS_DATABASE_ROLE,
        password_name=ACCESS_DATABASE_PASSWORD,
        check=check,
    )


def _set_reader_object_store(environ: MutableMapping[str, str], *, check: bool) -> None:
    """Give the object store the read-only user's keys, unless a secret key is set.

    Args:
        environ: The merged launch values; the keys are added to them.
        check: Whether this is a catalog check, which needs no object store.

    Raises:
        ValueError: Serving, and the read-only user's secret key is missing.
    """
    if _OBJECT_STORE_SECRET in environ:
        return
    secret = environ.get(READER_OBJECT_STORE_PASSWORD)
    if not secret:
        if not check:
            raise ValueError(
                "Checkout object store configuration is missing: "
                + READER_OBJECT_STORE_PASSWORD
                + _ACCESS_HINT
            )
        return
    _set_default(environ, "HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID", READER_OBJECT_STORE_USER)
    environ[_OBJECT_STORE_SECRET] = secret


def _checkout_defaults(root: Path, environ: MutableMapping[str, str], *, check: bool) -> None:
    """Fill the local stack's backend addresses and read-only accounts, unless set.

    The access login is filled in only together with the control database. A control
    database of the operator's own holds the keys of its own users, so checking them in the
    local stack would refuse every valid key. Qdrant's gRPC port likewise belongs to the
    local URL only, and a file that names none leaves it to the settings, which refuse a
    moved REST port without it.
    """
    if CONTROL_DB_URL not in environ:
        _set_reader_database(environ, check=check)
        _set_access_database(environ, check=check)
    _set_default(
        environ,
        "HARBORRAG_OBJECT_STORE_ENDPOINT_URL",
        f"http://localhost:{environ.get('RUSTFS_API_PORT', '9000')}",
    )
    _set_reader_object_store(environ, check=check)
    if "HARBORRAG_QDRANT_URL" not in environ:
        rest_port = environ.get("QDRANT_HTTP_PORT", "6333")
        environ["HARBORRAG_QDRANT_URL"] = f"http://localhost:{rest_port}"
        _set_default(environ, "HARBORRAG_QDRANT_GRPC_PORT", environ.get("QDRANT_GRPC_PORT"))
    _set_default(environ, "HARBORRAG_FALKORDB_HOST", "localhost")
    _set_default(environ, "HARBORRAG_FALKORDB_PORT", environ.get("FALKORDB_PORT", "6379"))
    _set_default(environ, "HARBORRAG_MODEL_CONFIG_PATH", str(root / "config/models/models.yaml"))
    _set_default(environ, "HARBORRAG_MCP_CONFIG_PATH", str(root / "config/mcp/server.yaml"))
    _anchor_paths_at_checkout(root, environ)


def _anchor_paths_at_checkout(root: Path, environ: MutableMapping[str, str]) -> None:
    """Resolve relative file settings against the checkout, wherever a client launches from."""
    for name in (
        "HARBORRAG_MODEL_CONFIG_PATH",
        "HARBORRAG_MCP_CONFIG_PATH",
        "HARBORRAG_MCP_AUDIT_PATH",
    ):
        if value := environ.get(name):
            environ[name] = str(_from_root(root, value))


def _resolve_db_line(variable: str, environ: MutableMapping[str, str], *, check: bool) -> None:
    """Interpolate the file-supplied database URL ``variable`` against the merged values.

    env/.env.mcp or an ``--env-file`` may carry a line written with ``${NAME}``
    references, and serving the literal template would fail at connect time. Of the
    database file, only ``DATABASE_FILE_NAMES`` are among the merged values, so a
    reference to the owner's credentials stays unset. An empty line falls back to the
    derived read-only URL. A reference that cannot be resolved stops serving with its name,
    while a catalog check, which never opens the database, drops the line.
    """
    if variable not in environ:
        return
    try:
        url = resolve_compose_references(environ[variable], environ, label=variable)
    except ValueError:
        if not check:
            raise
        url = ""
    if url.strip():
        environ[variable] = url
    else:
        del environ[variable]


def _file_values(
    path: Path, *, database_file: Path | None, transport: Literal["stdio", "http"]
) -> dict[str, str]:
    """Read the values of ``path`` that an env file may give this run.

    The checkout's database file gives only ``DATABASE_FILE_NAMES``, however its path is
    written. On an HTTP run no file gives ``HARBORRAG_MCP_API_KEY``, which only a stdio
    server acts with.

    Args:
        path: The env file to read.
        database_file: The checkout's database env file, or ``None`` outside a checkout.
        transport: The transport the server is launched with.

    Returns:
        The values to merge, by name.
    """
    values = read_compose_env_file(path)
    if database_file is not None and path.resolve() == database_file.resolve():
        values = {name: value for name, value in values.items() if name in DATABASE_FILE_NAMES}
    if transport == "http":
        values.pop(API_KEY_VARIABLE, None)
    return values


def _without_owner_secrets(values: Mapping[str, str], protected: Set[str]) -> dict[str, str]:
    """Drop the owner credentials and secrets key a file supplied, keeping the caller's own."""
    return {
        name: value for name, value in values.items() if name in protected or name not in _WITHHELD
    }


def load_launch_environment(
    *,
    checkout_root: Path | None,
    env_files: Sequence[Path] = (),
    check: bool = False,
    transport: Literal["stdio", "http"] = "stdio",
    environ: MutableMapping[str, str] | None = None,
) -> None:
    """Load env files as data into the environment, under the process environment.

    A value already in the environment is never replaced. With a checkout root, the
    checkout's database, model and MCP files are read first, then ``env_files`` in order,
    and the backend addresses and read-only accounts are filled in. The database file gives
    only ``DATABASE_FILE_NAMES``, never its owner credentials, its secrets key or its
    control database line, which is the host CLI's owner URL. Any other file's owner
    credentials and secrets key may fill in a ``${NAME}`` reference of a database URL, but
    are not copied into the environment themselves. On an HTTP run no file gives
    ``HARBORRAG_MCP_API_KEY``. No value is printed or quoted in an error.

    Args:
        checkout_root: The repository checkout of a local stack, or ``None`` for an
            installed deployment.
        env_files: More env files, each overriding the ones before it.
        check: Whether this is a catalog check, which needs no backend values.
        transport: The transport the server is launched with.
        environ: The mapping to fill; the process environment when ``None``.

    Raises:
        ValueError: The checkout root is missing, an env file is missing or malformed,
            or, when serving, a read-only password or a referenced value is unset.
        OSError: An env file exists but cannot be read.
    """
    target = os.environ if environ is None else environ
    protected = set(target)
    pending = dict(target)
    files: list[Path] = []
    database_file: Path | None = None
    root = checkout_root.resolve() if checkout_root is not None else None
    if root is not None:
        if not root.is_dir():
            raise ValueError(f"Checkout root does not exist: {root}")
        database_file = _from_root(root, target.get("DATABASE_ENV_FILE", "env/.env.database"))
        files.append(database_file)
        files.append(_from_root(root, target.get("MODEL_ENV_FILE", "env/.env.models")))
        mcp_file = _from_root(root, target.get("MCP_ENV_FILE", "env/.env.mcp"))
        if mcp_file.is_file():
            files.append(mcp_file)
    files.extend(env_files)
    for path in files:
        values = _file_values(path, database_file=database_file, transport=transport)
        pending.update((name, value) for name, value in values.items() if name not in protected)
    for variable in (CONTROL_DB_URL, ACCESS_DB_URL):
        if variable not in protected:
            _resolve_db_line(variable, pending, check=check)
    if root is not None:
        _checkout_defaults(root, pending, check=check)
    target.update(_without_owner_secrets(pending, protected))
