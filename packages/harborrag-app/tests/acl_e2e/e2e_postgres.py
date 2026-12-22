"""Guard the opt-in PostgreSQL outage on a local development stack.

Only the explicitly selected Docker container may be restarted. Bind it to the control
database by its published port and verify the API's canary identity against that database.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
from e2e_target import REQUEST_TIMEOUT_SECONDS, wait_for
from sqlalchemy import URL, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
)
from harborrag_core.contracts.access import CallerSummary
from harborrag_core.security.api_keys import hash_matches, parse_key
from harborrag_core.security.canary_corpus import TENANT_A

POSTGRES_STOP_VARIABLE = "HARBORRAG_E2E_POSTGRES_STOP_COMMAND"
POSTGRES_START_VARIABLE = "HARBORRAG_E2E_POSTGRES_START_COMMAND"
READY_AFTER_START = timedelta(minutes=5)
"""Temporal shares PostgreSQL, so readiness waits on it too."""
FATAL_SQLSTATES = frozenset({"28000", "28P01", "3D000"})
"""A refused login, a refused password and an unknown database: no restart fixes them."""
INSPECT = (
    "{{.Id}} {{.State.Running}} "
    '{{if or .HostConfig.AutoRemove (index .HostConfig "Tmpfs")}}ephemeral{{else}}persistent{{end}}'
    '{{range .Mounts}}{{if eq .Type "tmpfs"}}-tmpfs{{end}}{{end}} '
    '{{json (index .HostConfig.PortBindings "5432/tcp")}}'
)
"""Inspect only non-secret fields, covering both --tmpfs and --mount type=tmpfs."""
PAIR_ERROR = (
    f"Set both {POSTGRES_STOP_VARIABLE} and {POSTGRES_START_VARIABLE} to "
    "'docker stop NAME' and 'docker start NAME' for the same disposable container"
)


def postgres_container(environ: Mapping[str, str]) -> str | None:
    """Accept only an explicit stop/start pair for one container, or neither.

    Raises:
        ValueError: The commands are incomplete or name different or unsupported targets.
    """
    stop = environ.get(POSTGRES_STOP_VARIABLE)
    start = environ.get(POSTGRES_START_VARIABLE)
    if stop is None and start is None:
        return None
    match shlex.split(stop or ""):
        case ["docker", "stop", name] if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            if shlex.split(start or "") == ["docker", "start", name]:
                return name
    raise ValueError(PAIR_ERROR)


def stack_owner(dsn: str) -> AsyncEngine:
    """Replace stale pooled connections on the first audit read after a restart."""
    return create_control_plane_engine(dsn, pool_pre_ping=True)


async def require_stack_identity(
    owner: AsyncEngine, client: httpx.AsyncClient, raw_key: str
) -> None:
    """Match the API's verified dev caller to the active canary key in the control DB.

    Raises:
        ValueError: The API and the database cannot be tied to this canary reset.
    """
    parsed = parse_key(raw_key)
    if parsed is None or parsed.environment != "dev":
        raise ValueError("Expected a development canary key")
    response = await client.get("/v1/me")
    response.raise_for_status()
    me = CallerSummary.model_validate(response.json())
    async with aclosing(SqlPermissionReader(owner, timeout=timedelta(seconds=5))) as reader:
        stored = await reader.load_key(me.key_id)
    if (
        me.tenant_id != TENANT_A
        or me.key_id != parsed.key_id
        or stored is None
        or stored.environment != "dev"
        or stored.caller.tenant_id != TENANT_A
        or stored.caller.principal_id != me.principal_id
        or stored.revoked_at is not None
        or stored.expires_at <= datetime.now(UTC)
        or not hash_matches(raw_key, stored.secret_hash)
    ):
        raise ValueError("The API and control database do not share the active canary key")


def checked_container_id(database: URL, inspection: str) -> str:
    """Pin a running, restartable container to the control database's loopback port.

    A port published on every interface counts, as ``0.0.0.0``, ``::`` or the empty
    ``HostIp`` that ``docker run -p 5432:5432`` records.

    Raises:
        ValueError: The mapping is missing, ambiguous or unsafe to restart.
    """
    container_id, running, storage, ports = inspection.split(maxsplit=3)
    if (
        running != "true"
        or storage != "persistent"
        or not re.fullmatch("[a-f0-9]{64}", container_id)
    ):
        raise ValueError("Expected a running PostgreSQL container without --rm or tmpfs mounts")
    if database.host not in {"127.0.0.1", "localhost", "::1"} or database.query.keys() & {
        "host",
        "port",
        "hostaddr",
        "service",
    }:
        raise ValueError("The outage requires a single loopback PostgreSQL address")
    addresses = {"", "::", "::1"} if database.host == "::1" else {"", "0.0.0.0", "127.0.0.1"}
    for binding in json.loads(ports) or []:
        if binding["HostIp"] in addresses and binding["HostPort"] == str(database.port or 5432):
            return container_id
    raise ValueError("The PostgreSQL container must publish the control database's fixed port")


async def _docker(*args: str) -> str:
    """Run a bounded Docker command on the local default context without echoing output."""
    process = await asyncio.create_subprocess_exec(
        "docker",
        "--context",
        "default",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(45):
            output, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError(f"Docker {args[0]} failed with status {process.returncode}")
    return output.decode().strip()


@asynccontextmanager
async def stack_postgres_stopped(
    api_url: str, owner: AsyncEngine, container: str
) -> AsyncIterator[None]:
    """Restart the verified container on exit and wait for both SQL and API readiness.

    When the block fails, its own error is raised even if the restart fails too; the
    restart failure is added to it as a note that names the step and the error's type,
    never its message, so a leak the block found is never hidden behind a Docker or
    readiness error.
    """
    inspection = await _docker("inspect", "--type", "container", "--format", INSPECT, container)
    container_id = checked_container_id(owner.url, inspection)
    try:
        await _docker("stop", container_id)
        yield
    except BaseException as failure:
        note = await _restart_failure(api_url, owner, container_id)
        if note is not None:
            failure.add_note(note)
        raise
    await _docker("start", container_id)
    await _wait_until_ready(api_url, owner)


async def _restart_failure(api_url: str, owner: AsyncEngine, container_id: str) -> str | None:
    """Restart PostgreSQL after a failed block; describe the restart if it fails too.

    Returns:
        ``None`` once SQL and ``/readyz`` answer again, else a note naming the step that
        failed and its error's type, and warning that PostgreSQL may still be down.
    """
    step = "docker start"
    try:
        await _docker("start", container_id)
        step = "the wait for SQL and /readyz"
        await _wait_until_ready(api_url, owner)
    except Exception as restart:
        return (
            f"Restarting PostgreSQL after the failure also failed at {step} "
            f"({type(restart).__name__}). PostgreSQL may still be down: start the container "
            "and check /readyz before the next run."
        )
    return None


async def _wait_until_ready(api_url: str, owner: AsyncEngine) -> None:
    """Wait until SQL and ``/readyz`` both answer, retrying what ``restart_retries`` accepts."""
    async with httpx.AsyncClient(base_url=api_url, timeout=REQUEST_TIMEOUT_SECONDS) as client:

        async def ready() -> bool:
            """Tell whether SQL and ``/readyz`` answer; raise what no restart fixes."""
            try:
                async with owner.connect() as connection:
                    await connection.execute(select(1))
                return (await client.get("/readyz")).status_code == httpx.codes.OK
            except Exception as error:
                if not restart_retries(error):
                    raise
                return False

        await wait_for(ready, within=READY_AFTER_START, what="SQL and /readyz recovery")


def restart_retries(error: BaseException) -> bool:
    """Tell whether ``error`` is one a restarting PostgreSQL or API raises for a while.

    SQLAlchemy passes a connect error on unwrapped. PostgreSQL can answer the readiness
    probe's SSLRequest while it still refuses sessions with ``CannotConnectNowError``. A
    socket the server or Docker's port proxy drops raises ``OSError``, or
    ``ConnectionDoesNotExistError`` when it is lost mid-handshake, and an API not yet
    listening raises ``httpx.TransportError``. A failed query raises a ``DBAPIError``,
    retried unless its SQLSTATE is one of ``FATAL_SQLSTATES``. A refused password or an
    unknown database, wrapped or not, fails at once.

    Args:
        error: What one readiness check raised.

    Returns:
        Whether to check again.
    """
    import asyncpg

    if isinstance(error, DBAPIError):
        return _sqlstate(error) not in FATAL_SQLSTATES
    return isinstance(
        error,
        (
            asyncpg.CannotConnectNowError,
            asyncpg.ConnectionDoesNotExistError,
            OSError,
            httpx.TransportError,
        ),
    )


def _sqlstate(error: DBAPIError) -> str | None:
    """Return the SQLSTATE of the driver error under ``error``, or ``None`` without one."""
    for candidate in (error.orig, getattr(error.orig, "__cause__", None)):
        state = getattr(candidate, "sqlstate", None)
        if isinstance(state, str):
            return state
    return None
