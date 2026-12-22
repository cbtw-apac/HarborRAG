"""Host-side connection settings derived from a checkout's Compose env files.

The Compose stack reads ``env/.env.database`` itself. A process on the host (the
MCP checkout launcher, the operator CLI) has to translate the same values into
the ``HARBORRAG_*`` settings it would receive in a container. This is the one
place that translation lives, so both agree on quoting (python-dotenv follows
the same rules Compose applies) and on how the control-database URL is built.
"""

from __future__ import annotations

import re
from collections import ChainMap
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

DATABASE_ENV_FILE = Path("env/.env.database")
API_ENV_FILE = Path("env/.env.api")
OWNER_USER = "POSTGRES_USER"
OWNER_PASSWORD = "POSTGRES_PASSWORD"  # noqa: S105 - a variable name, not a value
CONTROL_DB_URL = "HARBORRAG_CONTROL_DB_URL"
SECRETS_ENCRYPTION_KEY = "HARBORRAG_SECRETS_ENCRYPTION_KEY"  # noqa: S105 - a variable name
LOCAL_SOURCE_ROOT = "HARBORRAG_LOCAL_SOURCE_ROOT"
TENANT_ID = "HARBORRAG_TENANT_ID"
CORPUS_MODE_KEYS = ("HARBORRAG_CORPUS_ACCESS_MODE", "HARBORRAG_CORPUS_SHARED_TENANT_ID")
CONNECTOR_ENV_FILE = Path("env/.env.connector")
CONNECTOR_ENV_OVERRIDE = "CONNECTOR_ENV_FILE"
LOCAL_SOURCE_PATH = "LOCAL_SOURCE_PATH"
DEFAULT_LOCAL_SOURCE_PATH = "docs"
"""The host folder ``scripts/deployment/dev.sh`` mounts when nothing names one."""

_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
"""``${NAME}`` and ``${NAME:-default}``, the two forms the env-example files use."""


def read_compose_env_file(path: Path) -> dict[str, str]:
    """Parse a Compose-style env file, unquoting values as Compose does."""
    from dotenv.parser import parse_stream

    if not path.is_file():
        raise ValueError(f"Environment file does not exist: {path}")
    values: dict[str, str] = {}
    with path.open(encoding="utf-8") as stream:
        for binding in parse_stream(stream):
            if binding.error:
                raise ValueError(f"Invalid environment file {path} at line {binding.original.line}")
            if binding.key is not None and binding.value is not None:
                values[binding.key] = binding.value
    return values


def checkout_object_store_credentials(path: Path) -> dict[str, str]:
    """Return the MinIO root pair as the object-store settings a host CLI reads.

    The rest of ``env/.env.database`` (Postgres passwords above all) is not mapped. The
    control database is only taken from it through an explicit ``HARBORRAG_CONTROL_DB_URL``
    line (see :func:`checkout_control_db_override`), together with the secrets key that
    database's stored secrets are encrypted under. A missing file, or one without both
    values, yields ``{}``.
    """
    if not path.is_file():
        return {}
    values = read_compose_env_file(path)
    user, password = values.get("MINIO_ROOT_USER"), values.get("MINIO_ROOT_PASSWORD")
    if not user or not password:
        return {}
    return {
        "HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID": user,
        "HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY": password,
    }


def missing_control_db_values(
    values: Mapping[str, str], *, user_name: str = OWNER_USER, password_name: str = OWNER_PASSWORD
) -> list[str]:
    """Return the names of the database values that are missing or blank."""
    return [name for name in (user_name, password_name, "POSTGRES_DB") if not values.get(name)]


def control_db_url_from_compose(
    values: Mapping[str, str],
    *,
    user_name: str = OWNER_USER,
    password_name: str = OWNER_PASSWORD,
    host: str = "localhost",
) -> str:
    """Return the asyncpg URL a host process uses to reach the Compose PostgreSQL.

    ``user_name``/``password_name`` select which credential pair to embed (the
    owner account, or the MCP reader role once provisioned). Raises ValueError
    naming the values that are missing.
    """
    missing = missing_control_db_values(values, user_name=user_name, password_name=password_name)
    if missing:
        raise ValueError("Checkout database configuration is missing: " + ", ".join(missing))
    user = quote(values[user_name], safe="")
    password = quote(values[password_name], safe="")
    database = quote(values["POSTGRES_DB"], safe="")
    port = values.get("POSTGRES_PORT", "5432")
    return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{database}"


def checkout_control_db_url(root: Path) -> str | None:
    """Return a checkout's owner-credential URL, or None without a database env file."""
    path = root / DATABASE_ENV_FILE
    if not path.is_file():
        return None
    return control_db_url_from_compose(read_compose_env_file(path))


def resolve_compose_references(value: str, lookup: Mapping[str, str], *, label: str) -> str:
    """Substitute ``${NAME}`` and ``${NAME:-default}`` from ``lookup``, verbatim.

    Raises ValueError naming ``label`` and every reference that resolves to nothing, so a
    caller never builds a URL with an empty user or database. Values are never echoed.
    """
    unresolved: list[str] = []

    def substitute(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        resolved = lookup.get(name) or default
        if resolved is None:
            unresolved.append(name)
            return ""
        return resolved

    resolved = _REFERENCE.sub(substitute, value)
    if unresolved:
        raise ValueError(f"{label} references unset variables: " + ", ".join(unresolved))
    return resolved


def checkout_control_db_override(path: Path, environ: Mapping[str, str]) -> str | None:
    """Return the ``HARBORRAG_CONTROL_DB_URL`` line of ``path``, interpolated, or None.

    The line is opt-in: a file that only holds the ``POSTGRES_*`` values never points a
    host process at the stack's database. References resolve as Compose resolves them,
    ``environ`` first and then the file, so the line can reuse the file's credentials.
    Substitution is verbatim, not URL-quoted. Raises ValueError naming any reference that
    resolves to nothing, rather than yielding a URL with an empty user or database.
    """
    if not path.is_file():
        return None
    values = read_compose_env_file(path)
    template = values.get(CONTROL_DB_URL, "").strip()
    if not template:
        return None
    return resolve_compose_references(
        template, ChainMap(dict(environ), values), label=f"{CONTROL_DB_URL} in {path}"
    )


def checkout_secrets_encryption_key(path: Path) -> str | None:
    """Return the stack's ``HARBORRAG_SECRETS_ENCRYPTION_KEY``, or None when blank.

    A host process that uses the file's control-database line reads secrets the API and
    worker stored under this key, so the two must travel together.
    """
    if not path.is_file():
        return None
    key = read_compose_env_file(path).get(SECRETS_ENCRYPTION_KEY, "")
    return key if key.strip() else None


def checkout_local_source_root(path: Path) -> str | None:
    """Return the stack's ``HARBORRAG_LOCAL_SOURCE_ROOT``, or None when blank.

    The API and workers see local sources under this container path, so a host CLI
    validates stored ``local_file`` connections against the same root.
    """
    if not path.is_file():
        return None
    root = read_compose_env_file(path).get(LOCAL_SOURCE_ROOT, "").strip()
    return root or None


def checkout_local_source_dir(root: Path, environ: Mapping[str, str]) -> Path:
    """Return the host folder ``scripts/deployment/dev.sh`` mounts for local sources.

    It is read as dev.sh reads it: the last ``LOCAL_SOURCE_PATH`` line of the connector
    env file, which ``CONNECTOR_ENV_FILE`` in ``environ`` may name instead of
    ``env/.env.connector``. A blank value gives ``docs``, and so does a checkout without
    ``env/.env.connector``. A relative path, without a leading ``./``, is anchored at
    ``root``. An exported ``LOCAL_SOURCE_PATH`` is ignored, as dev.sh ignores it.

    Args:
        root: The checkout or project directory the command runs in.
        environ: Process environment, read only for ``CONNECTOR_ENV_FILE``.

    Returns:
        The folder, whether it exists or not.

    Raises:
        ValueError: The connector env file cannot be parsed, or the one that
            ``CONNECTOR_ENV_FILE`` names is missing.
    """
    configured = environ.get(CONNECTOR_ENV_OVERRIDE, "").strip()
    env_file = root / (configured or CONNECTOR_ENV_FILE)
    values = read_compose_env_file(env_file) if configured or env_file.is_file() else {}
    folder = values.get(LOCAL_SOURCE_PATH, "").strip() or DEFAULT_LOCAL_SOURCE_PATH
    return Path(folder) if Path(folder).is_absolute() else root / folder.removeprefix("./")


def checkout_corpus_mode(path: Path) -> dict[str, str]:
    """Return the non-blank corpus-mode lines of ``path``, the API's env file.

    The API reads chat from the corpus in the mode these two variables name, so a host CLI
    must agree with it. Nothing else in that file (its hostnames, tokens and DSNs) is read.
    """
    if not path.is_file():
        return {}
    values = read_compose_env_file(path)
    return {name: values[name].strip() for name in CORPUS_MODE_KEYS if values.get(name, "").strip()}


def checkout_tenant_id(path: Path) -> str | None:
    """Return the stack's ``HARBORRAG_TENANT_ID`` from the API's env file, or None.

    The stack's workers and API act in this tenant, so it is the tenant a host CLI falls
    back to when nothing more specific names one.
    """
    if not path.is_file():
        return None
    return read_compose_env_file(path).get(TENANT_ID, "").strip() or None


def checkout_environment_name(root: Path) -> str | None:
    """Return the ``HARBORRAG_ENV`` the checkout's API runs with, or None when unset."""
    path = root / API_ENV_FILE
    if not path.is_file():
        return None
    value = read_compose_env_file(path).get("HARBORRAG_ENV", "").strip()
    return value or None
