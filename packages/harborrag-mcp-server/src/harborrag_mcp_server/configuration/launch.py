"""Checkout environment adapter for the MCP command.

Installed deployments provide HARBORRAG_* settings directly. The checkout
wrapper uses this adapter to read local Compose env files without executing
their contents as shell code or duplicating backend defaults in Bash.
The server it configures connects with its read-only accounts, never with the
Postgres owner or the MinIO root credentials of ``env/.env.database``.
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping, Sequence
from pathlib import Path

from harborrag_runtime.config.checkout import (
    CONTROL_DB_URL,
    control_db_url_from_compose,
    missing_control_db_values,
    read_compose_env_file,
    resolve_compose_references,
)

READER_DATABASE_ROLE = "harborrag_mcp"
READER_DATABASE_PASSWORD = "POSTGRES_MCP_PASSWORD"  # noqa: S105 - a variable name, not a value
ACCESS_DATABASE_ROLE = "harborrag_search"
"""The read-only login permission lookups use; the MCP login cannot read the access tables."""
ACCESS_DATABASE_PASSWORD = "POSTGRES_SEARCH_PASSWORD"  # noqa: S105 - a variable name, not a value
ACCESS_DB_URL = "HARBORRAG_ACCESS_DB_URL"
READER_OBJECT_STORE_USER = "harborrag-mcp"
READER_OBJECT_STORE_PASSWORD = "MINIO_MCP_PASSWORD"  # noqa: S105 - a variable name, not a value
_ACCESS_HINT = "; 'scripts/deployment/dev.sh mcp-access' sets the MCP passwords"
_OBJECT_STORE_SECRET = "HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY"  # noqa: S105 - a setting name


def _from_root(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def _set_default(environ: MutableMapping[str, str], name: str, value: str | None) -> None:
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
    local stack would refuse every valid key.
    """
    if CONTROL_DB_URL not in environ:
        _set_reader_database(environ, check=check)
        _set_access_database(environ, check=check)
    _set_default(
        environ,
        "HARBORRAG_OBJECT_STORE_ENDPOINT_URL",
        f"http://localhost:{environ.get('MINIO_API_PORT', '9000')}",
    )
    _set_reader_object_store(environ, check=check)
    _set_default(
        environ,
        "HARBORRAG_QDRANT_URL",
        f"http://localhost:{environ.get('QDRANT_HTTP_PORT', '6333')}",
    )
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

    env/.env.mcp or an ``--env-file`` may carry a line written with ${POSTGRES_*}
    references; serving the literal template would fail at connect time. An empty line
    falls back to the derived read-only URL. A reference that cannot be resolved stops
    serving with its name, while a catalog check, which never opens the database, drops
    the line.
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


def load_launch_environment(
    *,
    checkout_root: Path | None,
    env_files: Sequence[Path] = (),
    check: bool = False,
    environ: MutableMapping[str, str] | None = None,
) -> None:
    """Load data files with process env precedence and checkout-only adapters.

    The checkout's database env file never supplies HARBORRAG_CONTROL_DB_URL: its line
    is the host CLI's owner URL, and the server reads with its own role.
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
        for name, value in read_compose_env_file(path).items():
            if name in protected or (path == database_file and name == CONTROL_DB_URL):
                continue
            pending[name] = value
    for variable in (CONTROL_DB_URL, ACCESS_DB_URL):
        if variable not in protected:
            _resolve_db_line(variable, pending, check=check)
    if root is not None:
        _checkout_defaults(root, pending, check=check)
    target.update(pending)
