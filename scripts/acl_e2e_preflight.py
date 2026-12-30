"""Read-only checks that the dev stack is ready for ``make acl-e2e-stack``.

``make acl-e2e-stack`` runs this before ``harborrag acl canary-reset --yes``, whose CLI start
migrates the control database to this checkout's head. A database at another revision
means the stack runs images built from other code, so the checks refuse before anything
writes. They migrate nothing, send HTTP requests only to loopback URLs, retry nothing, and
never print the database URL, which holds a password.

Typical usage example:

    python scripts/acl_e2e_preflight.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from asyncpg import PostgresError
from sqlalchemy.exc import SQLAlchemyError

from harborrag_adapters.repositories.database.control_plane import migrations
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.migrations import (
    current_revision,
    head_revision,
)
from harborrag_app.cli.environment import load_project_environment
from harborrag_app.cli.project import UnsafeProjectError, find_legacy_checkout
from harborrag_engine.security.canary_reset import RESET_ENVIRONMENT
from harborrag_runtime.config.checkout import (
    CONTROL_DB_URL,
    LOCAL_SOURCE_ROOT,
    checkout_environment_name,
)

ENVIRONMENT = "HARBORRAG_ENV"
API_URL = "HARBORRAG_E2E_API_URL"
MCP_URL = "HARBORRAG_E2E_MCP_URL"
DEFAULT_API_URL = "http://127.0.0.1:8000"
"""The API the stack publishes on loopback; ``make acl-e2e-stack`` passes the same default."""
DEFAULT_MCP_URL = "http://127.0.0.1:8010/mcp"
"""The MCP endpoint the stack publishes on loopback; ``make acl-e2e-stack`` passes the same default."""
REBUILD = "rebuild the images: scripts/deployment/dev.sh up --build"
RESTORE = "rebuild the stack from a checkout at that revision, or restore the database backup"
"""The hint for a database ahead of this checkout, which a rebuild from it cannot fix."""
START_MCP = "start the MCP server: scripts/deployment/mcp.sh --build --http"
REFUSED = 2
"""The exit code of a refusal."""
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
REQUEST_TIMEOUT = timedelta(seconds=5)
DATABASE_TIMEOUT = timedelta(seconds=10)
MIGRATION_SCRIPTS = Path(migrations.__file__).with_name("alembic")
"""The Alembic scripts this checkout ships, where the control-plane migrations keep them."""
UNREADABLE_DATABASE = (
    ImportError,
    OSError,
    OverflowError,
    TypeError,
    ValueError,
    CommandError,
    PostgresError,
    SQLAlchemyError,
)
"""What opening and reading the database can raise: a missing driver, a refused or timed
out connection, a malformed URL, more than one stamped revision, a refusal by PostgreSQL,
and SQLAlchemy's own errors."""


@dataclass(frozen=True)
class _Probe:
    """One stack endpoint that must answer 200.

    Attributes:
        variable: The variable that names the endpoint's URL.
        default: The URL when the variable is unset or empty.
        path: The path requested at the URL's origin.
        hint: What to do when it does not answer 200.
    """

    variable: str
    default: str
    path: str
    hint: str


API_READY = _Probe(API_URL, DEFAULT_API_URL, "/readyz", REBUILD)
MCP_HEALTHY = _Probe(MCP_URL, DEFAULT_MCP_URL, "/healthz", START_MCP)


def _checkout_environment() -> str | None:
    """Return the environment the checkout's ``env/.env.api`` names, as the reset reads it."""
    try:
        checkout = find_legacy_checkout()
        return None if checkout is None else checkout_environment_name(checkout)
    except (UnsafeProjectError, ValueError, OSError):
        return None


def _environment_refusal() -> str | None:
    """Refuse unless ``HARBORRAG_ENV`` names dev, exported or in the checkout's ``env/.env.api``."""
    named = os.environ[ENVIRONMENT] if ENVIRONMENT in os.environ else _checkout_environment()
    if named == RESET_ENVIRONMENT:
        return None
    return (
        f"{ENVIRONMENT} must be {RESET_ENVIRONMENT}, exported or in env/.env.api; "
        f"it is {named or 'not set'}"
    )


def _loopback_url(probe: _Probe) -> str | None:
    """Return the probe's URL, or None when its variable names no http URL on this machine.

    Any user name and password in the variable are left out, so the URL is safe to print.
    """
    try:
        parts = urlsplit(os.environ.get(probe.variable) or probe.default)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or parts.hostname not in LOOPBACK_HOSTS:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    authority = host if port is None else f"{host}:{port}"
    return f"{parts.scheme}://{authority}{probe.path}"


async def _probe_refusal(probe: _Probe) -> str | None:
    """Refuse unless the probe's loopback URL answers 200, without following a redirect."""
    url = _loopback_url(probe)
    if url is None:
        return f"{probe.variable} must be an http URL on this machine: 127.0.0.1, localhost or ::1"
    try:
        async with httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT.total_seconds(), follow_redirects=False, trust_env=False
        ) as client:
            response = await client.get(url)
    except httpx.HTTPError as error:
        return f"{url} did not answer ({type(error).__name__}); {probe.hint}"
    if response.status_code != httpx.codes.OK:
        return f"{url} answered {response.status_code}; {probe.hint}"
    return None


async def read_revision(dsn: str) -> str | None:
    """Return the revision the database is stamped at, reading ``alembic_version`` only.

    Args:
        dsn: The database URL; it may hold a password.

    Returns:
        The stamped revision, or None for a database never migrated.
    """
    engine = create_control_plane_engine(dsn)
    try:
        async with (
            asyncio.timeout(DATABASE_TIMEOUT.total_seconds()),
            engine.connect() as connection,
        ):
            return await connection.run_sync(current_revision)
    finally:
        await engine.dispose()


async def _database_refusal() -> str | None:
    """Refuse unless ``HARBORRAG_CONTROL_DB_URL`` names a PostgreSQL at this checkout's head.

    A database behind the head gets the rebuild hint. One ahead of it gets ``RESTORE``,
    since the API built from this checkout would refuse to start on it.
    """
    dsn = os.environ.get(CONTROL_DB_URL, "")
    if not dsn.startswith("postgresql"):
        return (
            f"{CONTROL_DB_URL} must name the stack's PostgreSQL, exported or as a line in "
            "env/.env.database"
        )
    try:
        revision = await read_revision(dsn)
    except UNREADABLE_DATABASE as error:
        return f"cannot read the database {CONTROL_DB_URL} names ({type(error).__name__})"
    head = head_revision(dsn)
    if revision == head:
        return None
    if revision is not None and revision not in shipped_revisions():
        return (
            f"the control database is at revision {revision}, ahead of this checkout's "
            f"head {head}; {RESTORE}"
        )
    return (
        f"the control database is at revision {revision or 'none'}, not this checkout's "
        f"head {head}; {REBUILD}"
    )


def shipped_revisions() -> frozenset[str]:
    """Return every revision this checkout's migrations hold, its head included."""
    scripts = ScriptDirectory(str(MIGRATION_SCRIPTS))
    return frozenset(script.revision for script in scripts.walk_revisions())


def _source_root_refusal() -> str | None:
    """Refuse unless ``HARBORRAG_LOCAL_SOURCE_ROOT`` is set, as the reset requires."""
    if os.environ.get(LOCAL_SOURCE_ROOT, "").strip():
        return None
    return (
        f"{LOCAL_SOURCE_ROOT} is not set; export it for this run as the folder the stack's "
        "workers read local sources from, such as /data/sources"
    )


async def first_refusal() -> str | None:
    """Run the checks in order and return the first refusal, or None when all pass.

    The order is the environment, the API's ``/readyz``, the MCP server's ``/healthz``,
    the control database's revision, then the local source root. A check runs only when
    every earlier one passed, so outside dev nothing is requested or opened.

    Returns:
        One line naming what to fix, or None.
    """
    return (
        _environment_refusal()
        or await _probe_refusal(API_READY)
        or await _probe_refusal(MCP_HEALTHY)
        or await _database_refusal()
        or _source_root_refusal()
    )


def main() -> int:
    """Load the checkout's environment as the CLI does, then run the checks.

    Returns:
        0 when every check passes, or ``REFUSED`` after printing one line on stderr.
    """
    load_project_environment()
    refusal = asyncio.run(first_refusal())
    if refusal is None:
        print("the dev stack is ready for make acl-e2e-stack")
        return 0
    print(refusal, file=sys.stderr)
    return REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
