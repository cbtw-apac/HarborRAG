"""The project's protected environment files, loaded into the CLI process.

The deployment keeps connector credentials in ``env/.env.connector`` and model credentials
in ``env/.env.models``, and Compose hands those files to the worker and API containers. The
CLI runs on the host, so it loads the same files here and keeps one source of truth. The
real environment always wins, so an inline prefix or an exported variable still overrides
a file.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import typer

from harborrag_runtime.config.checkout import (
    CONTROL_DB_URL,
    LOCAL_SOURCE_ROOT,
    SECRETS_ENCRYPTION_KEY,
    checkout_control_db_override,
    checkout_local_source_root,
    checkout_object_store_credentials,
    checkout_secrets_encryption_key,
    checkout_tenant_id,
)
from harborrag_runtime.config.settings import DEFAULT_CONTROL_DB_URL

logger = logging.getLogger("harborrag.app.cli.environment")

_ENV_FILES: tuple[tuple[str, str], ...] = (
    ("CONNECTOR_ENV_FILE", "env/.env.connector"),
    ("PARSER_ENV_FILE", "env/.env.parser"),
    ("MODEL_ENV_FILE", "env/.env.models"),
)
"""The files the CLI loads whole, each with the override variable dev.sh honours.

They mirror the files dev.sh manages and Compose mounts into the worker, so a layout that
moves them stays the same for the CLI and the containers. ``env/.env.api`` and
``env/.env.database`` are not loaded whole. They point services at in-cluster hostnames and
at the API's own control-plane DSN, which would repoint a host CLI at addresses it cannot
reach. Of ``env/.env.database`` only the RustFS root pair, ``HARBORRAG_LOCAL_SOURCE_ROOT``
and an explicit ``HARBORRAG_CONTROL_DB_URL`` line, with the secrets key of that database,
are read. Of ``env/.env.api`` only ``HARBORRAG_TENANT_ID`` is read, and it is kept out of
the environment so a profile's tenant still outranks it.
"""


_stack_tenant_id: str | None = None


def stack_tenant_id() -> str | None:
    """Return the tenant the stack's ``env/.env.api`` named at the last environment load."""
    return _stack_tenant_id


def load_project_environment(root: Path | None = None) -> tuple[Path, ...]:
    """Load the connector, parser and model env files, and selected keys of two stack files.

    From the database and API env files only the keys ``_ENV_FILES`` describes are read. An
    exported variable, or one prefixed onto the command, always outranks a file. The API
    file's tenant is not exported. It is only recorded for :func:`stack_tenant_id`.

    Args:
        root: Directory the default file paths are relative to, or the working directory
            when ``None``.

    Returns:
        The files that supplied at least one value.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - dotenv ships with the CLI extras
        logger.debug("python-dotenv is unavailable; skipping project environment files")
        return ()
    base = root or Path.cwd()
    loaded: list[Path] = []
    for variable, default in _ENV_FILES:
        candidate = Path(os.environ.get(variable, default))
        path = candidate if candidate.is_absolute() else base / candidate
        if not path.is_file():
            continue
        load_dotenv(path, override=False)
        loaded.append(path)
    database_path = _database_env_file(base)
    if database_path is not None and _apply_database_values(database_path):
        loaded.append(database_path)
    api_path = _api_env_file(base)
    _record_stack_tenant(api_path)
    if _stack_tenant_id is not None and api_path is not None:
        loaded.append(api_path)
    if loaded:
        logger.debug("Loaded project environment files: %s", ", ".join(str(p) for p in loaded))
    return tuple(loaded)


def _record_stack_tenant(path: Path | None) -> None:
    """Remember the tenant ``path`` names, or forget the last one when it names none."""
    global _stack_tenant_id  # noqa: PLW0603 - one environment load per process, by design
    try:
        _stack_tenant_id = None if path is None else checkout_tenant_id(path)
    except (ValueError, OSError):
        logger.debug("Ignoring unreadable %s", path)
        _stack_tenant_id = None


def _apply_database_values(path: Path) -> bool:
    """Export the RustFS pair, control DB line and local source root of ``path``, if any is set."""
    applied = False
    if _apply_object_store_credentials(path):
        logger.info("Applied the RustFS credentials from %s", path)
        applied = True
    if _apply_control_db_url(path):
        logger.info("Applied %s from %s", CONTROL_DB_URL, path)
        applied = True
    if _apply_local_source_root(path):
        logger.info("Applied %s from %s", LOCAL_SOURCE_ROOT, path)
        applied = True
    return applied


def _database_env_file(base: Path) -> Path | None:
    """Return the env/.env.database whose selected keys the CLI may use, if any."""
    return checkout_env_file(base, "DATABASE_ENV_FILE", "env/.env.database")


def _api_env_file(base: Path) -> Path | None:
    """Return the env/.env.api whose tenant line the CLI may use, if any."""
    return checkout_env_file(base, "API_ENV_FILE", "env/.env.api")


def checkout_env_file(base: Path, override: str, relative: str) -> Path | None:
    """Return the stack file ``relative`` the CLI may read selected keys from, if any.

    Only a repository checkout runs the dev stack that file describes. Any other directory
    that happens to hold one is not that stack. The file is the checkout root's own, since
    ``base`` may be a directory below that root. An explicit ``override`` variable, named
    as dev.sh names it, is the operator's choice and is honoured anywhere.

    Args:
        base: Directory a relative override and the checkout search start from.
        override: Variable that may name the file instead.
        relative: The file's path from the checkout root.

    Returns:
        The file, whether it exists or not, or ``None`` outside a checkout.
    """
    explicit = os.environ.get(override, "").strip()
    if explicit:
        chosen = Path(explicit)
        return chosen if chosen.is_absolute() else base / chosen
    from harborrag_app.cli.project import UnsafeProjectError, active_project, find_legacy_checkout

    if active_project() is not None:
        return None
    try:
        checkout = find_legacy_checkout(base)
    except UnsafeProjectError:
        return None
    return None if checkout is None else checkout / relative


def _apply_object_store_credentials(path: Path) -> bool:
    """Export the RustFS pair from ``path`` where unset, and tell whether anything was set.

    A project's own .env or an exported variable outranks the checkout's pair.
    """
    try:
        credentials = checkout_object_store_credentials(path)
    except (ValueError, OSError):
        logger.debug("Ignoring unreadable %s", path)
        return False
    applied = False
    for name, value in credentials.items():
        if name not in os.environ:
            os.environ[name] = value
            applied = True
    return applied


def _apply_control_db_url(path: Path) -> bool:
    """Export the file's ``HARBORRAG_CONTROL_DB_URL`` line where unset, and tell whether it was.

    An exported value, even an empty one, is the operator being explicit and wins. A line
    that does not resolve is skipped with a warning that names the file and the unset
    variables, never a value. The file's ``HARBORRAG_SECRETS_ENCRYPTION_KEY`` comes along,
    again only where unset, because the stack's Postgres holds secrets the API and worker
    encrypted under it and the runtime refuses a non-sqlite control DB without one.
    """
    if CONTROL_DB_URL in os.environ:
        return False
    try:
        url = checkout_control_db_override(path, os.environ)
    except ValueError as exc:
        logger.warning("%s; using the default control DB", exc)
        return False
    except OSError:
        logger.debug("Ignoring unreadable %s", path)
        return False
    if url is None:
        return False
    os.environ[CONTROL_DB_URL] = url
    if SECRETS_ENCRYPTION_KEY not in os.environ:
        try:
            key = checkout_secrets_encryption_key(path)
        except (ValueError, OSError):
            key = None
        if key is not None:
            os.environ[SECRETS_ENCRYPTION_KEY] = key
            logger.info("Applied %s from %s", SECRETS_ENCRYPTION_KEY, path)
    return True


def _apply_local_source_root(path: Path) -> bool:
    """Export the file's ``HARBORRAG_LOCAL_SOURCE_ROOT`` where unset, and tell whether it was."""
    if LOCAL_SOURCE_ROOT in os.environ:
        return False
    try:
        root = checkout_local_source_root(path)
    except (ValueError, OSError):
        logger.debug("Ignoring unreadable %s", path)
        return False
    if root is None:
        return False
    os.environ[LOCAL_SOURCE_ROOT] = root
    return True


_REFUSAL = (
    "Refusing to ingest or change connections from a repo checkout in the local sqlite "
    "control DB: the stores are shared with the stack but run state and connections would "
    "not be. Set HARBORRAG_CONTROL_DB_URL to "
    "the stack's Postgres, exported or as a line in env/.env.database (rebuild the images "
    "first: scripts/deployment/dev.sh up --build)."
)


def checkout_write_refusal() -> str | None:
    """Return why a checkout may not write to the default sqlite control DB, if it may not."""
    from harborrag_app.cli.project import UnsafeProjectError, active_project, find_legacy_checkout

    if active_project() is not None:
        return None
    try:
        if find_legacy_checkout() is None:
            return None
    except UnsafeProjectError:
        return None
    configured = os.environ.get("HARBORRAG_CONTROL_DB_URL")
    if configured and not _is_default_control_db(configured):
        return None
    return _REFUSAL


def _sqlite_file(url: str) -> Path | None:
    """Return the database file a sqlite URL names, resolved against the CWD, or None.

    A hand parse, because sqlalchemy's URL parser would load sqlalchemy into every CLI start.
    """
    scheme, separator, rest = url.partition(":///")
    if not separator or not scheme.lower().startswith("sqlite"):
        return None
    database = rest.split("?", 1)[0]
    if not database or database == ":memory:":
        return None
    return Path(database).resolve()


def _is_default_control_db(url: str) -> bool:
    """Tell whether ``url`` is the default sqlite control DB, however it is spelled."""
    if url == DEFAULT_CONTROL_DB_URL:
        return True
    configured = _sqlite_file(url)
    return configured is not None and configured == _sqlite_file(DEFAULT_CONTROL_DB_URL)


def refuse_checkout_write() -> None:
    """Exit 1 with the refusal on stderr when a checkout may not write.

    Every ingest and source write calls it first.
    """
    message = checkout_write_refusal()
    if message is not None:
        typer.echo(message, err=True)
        raise typer.Exit(1)
