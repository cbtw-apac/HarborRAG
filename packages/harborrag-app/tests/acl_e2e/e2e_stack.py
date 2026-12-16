"""The target on a running stack: the keys file, the stack's stores and its PostgreSQL.

The stack mode reads the keys ``harborrag acl canary-reset --yes`` wrote, and the owner
login, the Qdrant URL and the namespace prefix from the checkout's settings, loaded as the
CLI loads them. Every client is paced under the stack's rate limits. Stopping PostgreSQL
runs the stop and start commands without a shell and waits for ``/readyz`` after. No URL,
key or command output is printed.

Typical usage example:

    async with stack_target("http://127.0.0.1:8000") as target:
        response = await target.client("eng.user").get("/v1/me")
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

import httpx
import sqlalchemy as sa
from e2e_target import (
    MATRIX_QUERY,
    REQUEST_TIMEOUT_SECONDS,
    CorpusIds,
    Credentials,
    E2eEndpoint,
    E2eMode,
    E2eTarget,
    wait_for,
)
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.types import TextContent
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.schemas_access import AclAuditLogRow
from harborrag_adapters.repositories.vector.qdrant import QdrantVectorConfig, QdrantVectorRepository
from harborrag_app.cli.environment import load_project_environment
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.security.canary_corpus import CANARY_CORPUS, CBTW, TENANT_B
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import EVIDENCE_INDEX
from harborrag_runtime.config.settings import RuntimeSettings

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
"""The checkout root, where a relative keys file and the stop and start commands resolve."""
API_URL_VARIABLE = "HARBORRAG_E2E_API_URL"
"""Set to a running API's base URL to run the suites against that stack."""
MCP_URL_VARIABLE = "HARBORRAG_E2E_MCP_URL"
"""The stack's MCP endpoint; when set, the outage test also checks the MCP tool calls."""
KEYS_FILE_VARIABLE = "HARBORRAG_E2E_KEYS_FILE"
POSTGRES_STOP_VARIABLE = "HARBORRAG_E2E_POSTGRES_STOP_COMMAND"
POSTGRES_START_VARIABLE = "HARBORRAG_E2E_POSTGRES_START_COMMAND"
DEFAULT_KEYS_FILE = Path(".harborrag/acl-canary/keys.json")
"""Where ``harborrag acl canary-reset --yes`` writes its keys, under the checkout root."""
_COMPOSE = (
    "docker compose --env-file env/.env.database -f deploy/compose/docker-compose.database.yml"
)
DEFAULT_POSTGRES_STOP_COMMAND = f"{_COMPOSE} stop postgres"
DEFAULT_POSTGRES_START_COMMAND = f"{_COMPOSE} start postgres"
READY_AFTER_START = timedelta(minutes=5)
"""How long the stack may take to answer ``/readyz`` again after PostgreSQL restarts.

Temporal shares the PostgreSQL container, so readiness waits on it too.
"""
KEY_NAMES = tuple(key.name for key in CANARY_CORPUS.keys)
SCAN_PAGE = 256
"""Points read per page when a tenant's points are counted or sampled."""
NOT_THE_STACKS_DATABASE = (
    "HARBORRAG_CONTROL_DB_URL does not name the stack's PostgreSQL; export it, or add it to "
    "env/.env.database, before a stack run"
)
"""The refusal when the checkout's settings name a database the canary reset did not fill."""
MCP_SEARCH_TOOL = "vector_search"
MCP_UNAVAILABLE_PREFIX = "unavailable:"


class CanaryCounts(Protocol):
    """The two counts that show a canary reset filled the stores a run reads."""

    async def audit_count(self, action: str | None = None) -> int:
        """Return how many audit rows hold ``action``, or all of them for ``None``."""
        ...

    async def point_count(self, tenant_id: str) -> int:
        """Return how many evidence points the tenant's collection holds."""
        ...


class StackStores:
    """The running stack's Qdrant and owner login, and its PostgreSQL stop and start.

    Args:
        api_url: The API's base URL, polled for ``/readyz`` after a restart.
        vectors: The stack's Qdrant, under its namespace prefix.
        owner: An engine on the stack's control database as its owner.
        commands: The PostgreSQL stop and start commands.
    """

    def __init__(
        self,
        api_url: str,
        vectors: QdrantVectorRepository,
        owner: AsyncEngine,
        commands: tuple[list[str], list[str]],
    ) -> None:
        self._api_url = api_url
        self._vectors = vectors
        self._owner = owner
        self._commands = commands

    async def point_count(self, tenant_id: str) -> int:
        """Return how many evidence points the tenant's collection holds."""
        return len(await self._points(tenant_id))

    async def sample_vector(self, tenant_id: str) -> tuple[str, tuple[float, ...]]:
        """Return the ID and dense vector of the tenant's point with the lowest ID."""
        point = min(await self._points(tenant_id), key=lambda record: record.id)
        return point.id, tuple(point.vector)

    async def audit_count(self, action: str | None = None) -> int:
        """Return how many audit rows hold ``action``, or all of them for ``None``."""
        statement = sa.select(sa.func.count()).select_from(AclAuditLogRow)
        if action is not None:
            statement = statement.where(AclAuditLogRow.action == action)
        async with self._owner.connect() as connection:
            return int((await connection.execute(statement)).scalar_one())

    def postgres_stopped(self) -> AbstractAsyncContextManager[None]:
        """Stop the stack's PostgreSQL for the block, then start it and wait until ready."""
        return stack_postgres_stopped(self._api_url, self._commands)

    def qdrant_stopped(self) -> AbstractAsyncContextManager[None]:
        """Refuse: the stack's Qdrant is not cut by these suites.

        Returns:
            Never; it raises instead.

        Raises:
            RuntimeError: Always; the Qdrant cut runs in process only.
        """
        raise RuntimeError("the Qdrant cut runs in process only")

    def embedded_inputs(self) -> Sequence[str] | None:
        """Return ``None``: the stack's embedder is out of reach."""
        return None

    async def _points(self, tenant_id: str) -> list[VectorIndexRecord]:
        """Return every evidence point of the tenant, page by page."""
        context = StorageOperationContext.system(tenant_id)
        points: list[VectorIndexRecord] = []
        cursor: str | None = None
        while True:
            page = await self._vectors.scan_records(
                EVIDENCE_INDEX, limit=SCAN_PAGE, cursor=cursor, context=context
            )
            points.extend(page.records)
            cursor = page.next_cursor
            if cursor is None:
                return points


def _vector_config(settings: RuntimeSettings) -> QdrantVectorConfig:
    """Return the stack's Qdrant as the checkout's settings name it, over REST."""
    return QdrantVectorConfig(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
        prefer_grpc=False,
        namespace_prefix=settings.storage_namespace_prefix,
        allow_insecure_remote=settings.env == "dev" and settings.qdrant_allow_insecure_remote,
    )


@asynccontextmanager
async def stack_target(
    api_url: str, environ: Mapping[str, str] = os.environ
) -> AsyncIterator[E2eTarget]:
    """Yield the target of the stack at ``api_url``, with the keys of its last canary reset.

    The checkout's env files are loaded as the CLI loads them, and ``os.environ`` is put
    back as it was when the block ends.

    Args:
        api_url: The API's base URL.
        environ: Where the keys file and the PostgreSQL commands are named.

    Yields:
        E2eTarget: The target, after its references were looked up.
    """
    keys_file = read_keys_file(keys_file_path(environ))
    async with AsyncExitStack() as stack:
        stack.callback(_restore_environment, dict(os.environ))
        load_project_environment(REPOSITORY_ROOT)
        settings = RuntimeSettings()
        owner_dsn = settings.control_db_url.get_secret_value()
        if not owner_dsn.startswith("postgresql"):
            raise ValueError(NOT_THE_STACKS_DATABASE)
        vectors = QdrantVectorRepository(_vector_config(settings))
        await vectors.connect()
        stack.push_async_callback(vectors.close)
        owner = create_control_plane_engine(owner_dsn)
        stack.push_async_callback(owner.dispose)
        stores = StackStores(api_url, vectors, owner, postgres_commands(environ))
        await require_canary_data(stores)
        target = E2eTarget(
            E2eMode.STACK,
            Credentials(keys_file.keys, keys_file.admin_keys),
            keys_file.corpus_ids,
            E2eEndpoint(
                api_url,
                lambda: PacedTransport(httpx.AsyncHTTPTransport()),
                timedelta(seconds=settings.access_cache_ttl_seconds),
                burst_transport=httpx.AsyncHTTPTransport,
            ),
            stores,
        )
        stack.push_async_callback(target.aclose)
        await target.look_up_references()
        yield target


def _restore_environment(saved: Mapping[str, str]) -> None:
    """Put ``os.environ`` back as it was before the checkout's env files were loaded."""
    os.environ.clear()
    os.environ.update(saved)


async def require_canary_data(stores: CanaryCounts) -> None:
    """Refuse stores that hold no canary reset: no audit row, or no CANARY-CBTW point.

    Without this, a checkout whose settings name another database or Qdrant namespace
    would count zero everywhere, and every "unchanged" check would pass untested.

    Args:
        stores: The stores the checkout's settings name.

    Raises:
        ValueError: The control database holds no audit row, or Qdrant no canary point.
    """
    if await stores.audit_count() == 0:
        raise ValueError(f"{NOT_THE_STACKS_DATABASE}: it holds no audit row")
    if await stores.point_count(CBTW) == 0:
        raise ValueError(
            "the Qdrant namespace the checkout's settings name holds no canary point; "
            "check HARBORRAG_QDRANT_URL and HARBORRAG_STORAGE_NAMESPACE_PREFIX"
        )


async def mcp_search_text(mcp_url: str, raw_key: str) -> str:
    """Call the stack's MCP ``vector_search`` once with ``raw_key`` and return its text.

    Args:
        mcp_url: The stack's MCP endpoint.
        raw_key: The key to present; never printed.

    Returns:
        The text of the call's content blocks, joined; an error text starts with its code.
    """
    transport = StreamableHttpTransport(mcp_url, headers={"Authorization": f"Bearer {raw_key}"})
    async with Client(transport) as client:
        result = await client.call_tool(
            MCP_SEARCH_TOOL, {"query": MATRIX_QUERY}, raise_on_error=False
        )
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


class KeysFile:
    """The keys file ``harborrag acl canary-reset --yes`` writes, read once.

    Args:
        payload: The parsed JSON object.
        now: The time the file's expiry is checked against.

    Raises:
        ValueError: The file is not a version 1 dev keys file, or it has expired.
    """

    def __init__(self, payload: Mapping[str, object], *, now: datetime) -> None:
        if payload.get("version") != 1 or payload.get("environment") != "dev":
            raise ValueError("the keys file is not a version 1 dev keys file")
        expires_at = payload.get("expires_at")
        if isinstance(expires_at, str) and datetime.fromisoformat(expires_at) <= now:
            raise ValueError("the keys in the keys file have expired; reset the test tenants again")
        self.keys = _strings(payload, "keys")
        self.admin_keys = _strings(payload, "admin_keys")
        self.corpus_ids = CorpusIds(
            _strings(payload, "project_ids"), _strings(payload, "source_ids")
        )
        missing = sorted(set(KEY_NAMES) - set(self.keys))
        if missing or {CBTW, TENANT_B} - set(self.admin_keys):
            raise ValueError(f"the keys file lacks corpus keys: {missing}")

    def __repr__(self) -> str:
        """Name nothing the file holds."""
        return "KeysFile(...)"


def _strings(payload: Mapping[str, object], name: str) -> Mapping[str, str]:
    """Return one string-to-string mapping of the keys file, or refuse it."""
    value = payload.get(name)
    if not isinstance(value, Mapping) or not all(
        isinstance(item, str) for pair in value.items() for item in pair
    ):
        raise ValueError(f"the keys file's {name} is not a mapping of strings")
    return MappingProxyType(dict(value))


def keys_file_path(environ: Mapping[str, str] = os.environ) -> Path:
    """Return the keys file the stack run reads: the variable's, or the default, at the root."""
    path = Path(environ.get(KEYS_FILE_VARIABLE) or DEFAULT_KEYS_FILE)
    return path if path.is_absolute() else REPOSITORY_ROOT / path


def read_keys_file(path: Path, *, now: datetime | None = None) -> KeysFile:
    """Read and check the keys file at ``path``.

    Args:
        path: The keys file.
        now: The time its expiry is checked against; now when ``None``.

    Returns:
        The keys and IDs it holds.

    Raises:
        ValueError: The file is not a keys file of this corpus, or it has expired.
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError("the keys file is not a JSON object")
    return KeysFile(payload, now=now or datetime.now(UTC))


@dataclass(frozen=True)
class Pacing:
    """How fast one client may send to a rate-limited stack.

    Attributes:
        per_second: Requests per second on every route.
        chat_per_second: Requests per second on chat completions.
        per_minute: Requests per minute on the routes ``capacity_prefixes`` name.
        capacity_prefixes: Path prefixes of the routes the per-minute capacity counts.
    """

    per_second: int = 8
    chat_per_second: int = 1
    per_minute: int = 50
    capacity_prefixes: tuple[str, ...] = (
        "/v1/chat/",
        "/v1/admin/ingestions",
        "/v1/admin/failures",
        "/v1/admin/schedules",
    )


class PacedTransport(httpx.AsyncBaseTransport):
    """A transport that holds each request back until the client's rate allows it.

    Args:
        inner: The transport that sends.
        pacing: The rates to keep under.
        clock: Monotonic clock, in seconds.
        sleep: Waits the given seconds.
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        pacing: Pacing = Pacing(),
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._inner = inner
        self._pacing = pacing
        self._clock = clock
        self._sleep = sleep
        self._sent: list[tuple[float, str]] = []
        self._lock = asyncio.Lock()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Wait for the client's rate, then send ``request``."""
        async with self._lock:
            await self._wait_for_room(request.url.path)
            self._sent.append((self._clock(), request.url.path))
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        """Close the inner transport."""
        await self._inner.aclose()

    def delay(self, path: str) -> float:
        """Return how long a request to ``path`` must wait before it may go."""
        now = self._clock()
        self._sent = [(sent, sent_path) for sent, sent_path in self._sent if now - sent < 60]
        windows = [(1.0, self._pacing.per_second, self._sent)]
        if path.startswith("/v1/chat/completions"):
            chat = [(sent, sent_path) for sent, sent_path in self._sent if sent_path == path]
            windows.append((1.0, self._pacing.chat_per_second, chat))
        if path.startswith(self._pacing.capacity_prefixes):
            counted = [
                entry for entry in self._sent if entry[1].startswith(self._pacing.capacity_prefixes)
            ]
            windows.append((60.0, self._pacing.per_minute, counted))
        return max((_room_after(now, *window) for window in windows), default=0.0)

    async def _wait_for_room(self, path: str) -> None:
        """Sleep until a request to ``path`` fits every window."""
        while (wait := self.delay(path)) > 0:
            await self._sleep(wait)


def _room_after(now: float, seconds: float, limit: int, sent: list[tuple[float, str]]) -> float:
    """Return how long until fewer than ``limit`` of ``sent`` lie in the last ``seconds``."""
    recent = sorted(at for at, _ in sent if now - at < seconds)
    if len(recent) < limit:
        return 0.0
    return recent[len(recent) - limit] + seconds - now


def postgres_commands(environ: Mapping[str, str] = os.environ) -> tuple[list[str], list[str]]:
    """Return the stack's PostgreSQL stop and start commands, split without a shell."""
    stop = environ.get(POSTGRES_STOP_VARIABLE) or DEFAULT_POSTGRES_STOP_COMMAND
    start = environ.get(POSTGRES_START_VARIABLE) or DEFAULT_POSTGRES_START_COMMAND
    return shlex.split(stop), shlex.split(start)


async def run_command(command: Sequence[str]) -> None:
    """Run one command from the checkout root, without a shell.

    Args:
        command: The program and its arguments.

    Raises:
        RuntimeError: The command exited with a status other than 0.
    """
    process = await asyncio.create_subprocess_exec(*command, cwd=REPOSITORY_ROOT)
    if await process.wait() != 0:
        raise RuntimeError(f"{command[0]} exited with status {process.returncode}")


@asynccontextmanager
async def stack_postgres_stopped(
    api_url: str, commands: tuple[list[str], list[str]]
) -> AsyncIterator[None]:
    """Stop the stack's PostgreSQL for the block, start it again and wait for ``/readyz``.

    Args:
        api_url: The API's base URL.
        commands: The stop and the start command.

    Yields:
        None: While PostgreSQL is stopped.
    """
    stop, start = commands
    try:
        await run_command(stop)
        yield
    finally:
        await run_command(start)
        async with httpx.AsyncClient(base_url=api_url, timeout=REQUEST_TIMEOUT_SECONDS) as client:

            async def ready() -> bool:
                try:
                    return (await client.get("/readyz")).status_code == httpx.codes.OK
                except httpx.TransportError:
                    return False

            await wait_for(ready, within=READY_AFTER_START, what="/readyz answering 200")
