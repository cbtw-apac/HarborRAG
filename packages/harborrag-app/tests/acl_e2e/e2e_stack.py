"""The target on a running stack: the keys file, the stack's stores and its PostgreSQL.

The stack mode reads the keys ``harborrag acl canary-reset --yes`` wrote, and the owner
login, the Qdrant URL and the namespace prefix from the checkout's settings, loaded as the
CLI loads them and unloaded again before any test runs. One pacer holds every paced
client's requests under the stack's rate limits, each user's together. An optional outage
restarts one verified development container and waits for ``/readyz`` afterward. No URL,
key or command output is printed.

Typical usage example:

    async with stack_target("http://127.0.0.1:8000") as target:
        response = await target.client("eng.user").get("/v1/me")
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

import httpx
import pytest
import sqlalchemy as sa
from e2e_checks import McpSearch
from e2e_postgres import (
    PAIR_ERROR,
    postgres_container,
    require_stack_identity,
    stack_owner,
    stack_postgres_stopped,
)
from e2e_target import (
    MATRIX_QUERY,
    CorpusIds,
    Credentials,
    E2eEndpoint,
    E2eMode,
    E2eTarget,
)
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_adapters.repositories.database.control_plane.schemas_access import AclAuditLogRow
from harborrag_adapters.repositories.vector.qdrant import QdrantVectorConfig, QdrantVectorRepository
from harborrag_app.cli.environment import load_project_environment
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_A, TENANT_B
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import EVIDENCE_INDEX
from harborrag_engine.security.access_service import MAX_CACHE_TTL
from harborrag_runtime.config.settings import RuntimeSettings

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
"""The checkout root, where a relative keys file resolves."""
API_URL_VARIABLE = "HARBORRAG_E2E_API_URL"
"""Set to a running API's base URL to run the suites against that stack."""
MCP_URL_VARIABLE = "HARBORRAG_E2E_MCP_URL"
"""The stack's MCP endpoint; when set, the outage test also checks the MCP tool calls."""
KEYS_FILE_VARIABLE = "HARBORRAG_E2E_KEYS_FILE"
DEFAULT_KEYS_FILE = Path(".harborrag/acl-canary/keys.json")
"""Where ``harborrag acl canary-reset --yes`` writes its keys, under the checkout root."""
KEY_NAMES = tuple(key.name for key in CANARY_CORPUS.keys)
SCAN_PAGE = 256
"""Points read per page when a tenant's points are counted or sampled."""
NOT_THE_STACKS_DATABASE = (
    "HARBORRAG_CONTROL_DB_URL does not name the stack's PostgreSQL; export it, or add it to "
    "env/.env.database, before a stack run"
)
"""The refusal when the checkout's settings name a database the canary reset did not fill."""
MCP_SEARCH_TOOL = "vector_search"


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
        container: The explicitly selected PostgreSQL container, if outage tests are enabled.
        mcp_url: The stack's MCP endpoint the outage test also checks, if one is named.

    Attributes:
        mcp_url: The stack's MCP endpoint, read with the checkout's env files loaded.
    """

    def __init__(
        self,
        api_url: str,
        vectors: QdrantVectorRepository,
        owner: AsyncEngine,
        container: str | None,
        mcp_url: str | None = None,
    ) -> None:
        """Bind the stack's stores and optional outage target to its API."""
        self._api_url = api_url
        self._vectors = vectors
        self._owner = owner
        self._container = container
        self.mcp_url = mcp_url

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
        """Skip disabled outages before the test sends any credentials to MCP."""
        if self._container is None:
            pytest.skip("Stack PostgreSQL outage disabled. " + PAIR_ERROR)
        return stack_postgres_stopped(self._api_url, self._owner, self._container)

    def qdrant_stopped(self) -> AbstractAsyncContextManager[None]:
        """Refuse: the stack's Qdrant is not cut by these suites.

        Returns:
            Never; it raises instead.

        Raises:
            RuntimeError: Always; the Qdrant cut runs in process only.
        """
        raise RuntimeError("the Qdrant cut runs in process only")

    def embedded_inputs(self) -> None:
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
async def stack_target(api_url: str) -> AsyncIterator[E2eTarget]:
    """Yield the target of the stack at ``api_url``, with the keys of its last canary reset.

    The settings, the keys file, the PostgreSQL commands and the MCP endpoint are all read
    with the checkout's env files loaded, as the CLI loads them, and ``os.environ`` is put
    back before any test runs.

    Args:
        api_url: The API's base URL.

    Yields:
        E2eTarget: The target, after its references were looked up.
    """
    with project_environment() as environ:
        settings = RuntimeSettings()
    container = postgres_container(environ)
    keys_file = read_keys_file(keys_file_path(environ))
    async with AsyncExitStack() as stack:
        if settings.env != "dev":
            raise ValueError("Stack ACL tests require a development environment")
        owner_dsn = settings.control_db_url.get_secret_value()
        if not owner_dsn.startswith("postgresql"):
            raise ValueError(NOT_THE_STACKS_DATABASE)
        vectors = QdrantVectorRepository(_vector_config(settings))
        await vectors.connect()
        stack.push_async_callback(vectors.close)
        owner = stack_owner(owner_dsn)
        stack.push_async_callback(owner.dispose)
        stores = StackStores(
            api_url, vectors, owner, container, environ.get(MCP_URL_VARIABLE) or None
        )
        await require_canary_data(stores)
        target = E2eTarget(
            E2eMode.STACK,
            Credentials(keys_file.keys, keys_file.admin_keys),
            keys_file.corpus_ids,
            stack_endpoint(api_url, Pacer(users=key_users(keys_file))),
            stores,
        )
        stack.push_async_callback(target.aclose)
        await require_stack_identity(owner, target.client("hr.user"), target.keys["hr.user"])
        await target.look_up_references()
        yield target


def stack_endpoint(api_url: str, pacer: Pacer) -> E2eEndpoint:
    """Return where a stack's clients send their requests, and its longest cache time.

    The stack's own ``HARBORRAG_ACCESS_CACHE_TTL_SECONDS`` cannot be read from here, and the
    checkout's may differ. The suites use the time only to bound a wait for a change to show
    or for a cached context to expire, so it is ``MAX_CACHE_TTL``, which no stack can pass.

    Args:
        api_url: The API's base URL.
        pacer: Holds the paced clients' requests under the stack's rate limits.

    Returns:
        The endpoint of the target's clients.
    """
    return E2eEndpoint(
        api_url,
        lambda: PacedTransport(httpx.AsyncHTTPTransport(), pacer),
        MAX_CACHE_TTL,
        burst_transport=httpx.AsyncHTTPTransport,
    )


@contextmanager
def project_environment() -> Iterator[Mapping[str, str]]:
    """Load the checkout's env files as the CLI does, and put ``os.environ`` back on exit.

    An exported variable outranks a file. Read every value the stack run needs inside the
    block: after it, no test of this or any other package sees the files' values.

    Yields:
        The environment with the files loaded, frozen as it was when they were.
    """
    saved = dict(os.environ)
    try:
        load_project_environment(REPOSITORY_ROOT)
        yield MappingProxyType(dict(os.environ))
    finally:
        os.environ.clear()
        os.environ.update(saved)


async def require_canary_data(stores: CanaryCounts) -> None:
    """Refuse stores that hold no canary reset: no audit row, or no CANARY-TENANT-A point.

    Without this, a checkout whose settings name another database or Qdrant namespace
    would count zero everywhere, and every "unchanged" check would pass untested.

    Args:
        stores: The stores the checkout's settings name.

    Raises:
        ValueError: The control database holds no audit row, or Qdrant no canary point.
    """
    if await stores.audit_count() == 0:
        raise ValueError(f"{NOT_THE_STACKS_DATABASE}: it holds no audit row")
    if await stores.point_count(TENANT_A) == 0:
        raise ValueError(
            "the Qdrant namespace the checkout's settings name holds no canary point; "
            "check HARBORRAG_QDRANT_URL and HARBORRAG_STORAGE_NAMESPACE_PREFIX"
        )


async def mcp_search(mcp_url: str, raw_key: str) -> McpSearch:
    """Call the stack's MCP ``vector_search`` once with ``raw_key``.

    Args:
        mcp_url: The stack's MCP endpoint.
        raw_key: The key to present; never printed.

    Returns:
        The tool error flag, text and structured result.
    """
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from mcp.types import TextContent

    transport = StreamableHttpTransport(mcp_url, headers={"Authorization": f"Bearer {raw_key}"})
    async with Client(transport) as client:
        result = await client.call_tool(
            MCP_SEARCH_TOOL, {"query": MATRIX_QUERY, "top_k": 20}, raise_on_error=False
        )
    text = "".join(block.text for block in result.content if isinstance(block, TextContent))
    return McpSearch(result.is_error, text, result.structured_content)


class KeysFile:
    """The keys file ``harborrag acl canary-reset --yes`` writes, read once.

    Args:
        payload: The parsed JSON object.
        now: The time the file's expiry is checked against.

    Raises:
        ValueError: The file is not a version 1 dev keys file, or it has expired.
    """

    def __init__(self, payload: Mapping[str, object], *, now: datetime) -> None:
        """Validate the reset and retain its keys and corpus IDs."""
        if payload.get("version") != 1 or payload.get("environment") != "dev":
            raise ValueError("the keys file is not a version 1 dev keys file")
        expires_at = payload.get("expires_at")
        if not isinstance(expires_at, str):
            raise ValueError("the keys file lacks an expiry")
        try:
            expiry = datetime.fromisoformat(expires_at)
        except ValueError:
            raise ValueError("the keys file has an invalid expiry") from None
        if expiry.tzinfo is None:
            raise ValueError("the keys file expiry requires a timezone")
        if expiry <= now:
            raise ValueError("the keys in the keys file have expired; reset the test tenants again")
        self.keys = _strings(payload, "keys")
        self.admin_keys = _strings(payload, "admin_keys")
        self.corpus_ids = CorpusIds(
            _strings(payload, "project_ids"), _strings(payload, "source_ids")
        )
        missing = sorted(set(KEY_NAMES) - set(self.keys))
        missing_admins = sorted({TENANT_A, TENANT_B} - set(self.admin_keys))
        if missing or missing_admins:
            raise ValueError(
                f"the keys file lacks corpus keys: {missing} "
                f"and acting admin keys of tenants: {missing_admins}"
            )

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
    """How fast each user may send to a rate-limited stack.

    The stack charges a request to the user, or the service group, its key acts as:
    ``/v1`` requests per second, chat completions per second on their own, and the
    capacity routes per calendar minute. A user's capacity requests go at least
    ``60 / per_minute`` seconds apart, never in a burst, so no minute holds more than
    ``per_minute`` of them, wherever it starts, and a user who sends one request at a
    time never waits longer than that spacing, or one second.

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
        "/v1/search",
        "/v1/chat/completions",
        "/v1/admin/ingestions",
        "/v1/admin/failures",
        "/v1/admin/schedules",
    )


class Pacer:
    """Holds each user's requests back until the stack's rates allow them.

    Every paced client of a run shares one pacer, because the stack counts a user's
    requests together, whichever of the user's keys sends them: CANARY-TENANT-A's acting
    admin and the acl.admin key both act as acl.admin@example.com. A request is charged
    to the user its ``Authorization`` value names in ``users``; any other value, such as
    a temporary key's or none, has windows of its own. Only digests of the values are
    kept.

    Args:
        pacing: The rates to keep under.
        users: The user each known ``Authorization`` value acts as.
        clock: Monotonic clock, in seconds.
        sleep: Waits the given seconds.
    """

    def __init__(
        self,
        pacing: Pacing = Pacing(),
        users: Mapping[str, str] = MappingProxyType({}),
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Start every user's windows empty."""
        self._pacing = pacing
        self._users = {_digest(value): user for value, user in users.items()}
        self._clock = clock
        self._sleep = sleep
        self._sent: dict[str, list[tuple[float, str]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait_for_turn(self, request: httpx.Request) -> None:
        """Sleep until ``request`` fits every window of its user, then count it there."""
        caller = _digest(request.headers.get("Authorization", ""))
        user = self._users.get(caller, caller)
        path = request.url.path
        async with self._locks.setdefault(user, asyncio.Lock()):
            while (wait := self._delay(user, path)) > 0:
                await self._sleep(wait)
            self._sent.setdefault(user, []).append((self._clock(), path))

    def _delay(self, user: str, path: str) -> float:
        """Return how long a request of ``user`` to ``path`` must wait before it may go."""
        now = self._clock()
        sent = [(at, sent_path) for at, sent_path in self._sent.get(user, []) if now - at < 60]
        self._sent[user] = sent
        windows = [(1.0, self._pacing.per_second, sent)]
        if path.startswith("/v1/chat/completions"):
            chat = [entry for entry in sent if entry[1] == path]
            windows.append((1.0, self._pacing.chat_per_second, chat))
        capacity = self._pacing.capacity_prefixes
        if path.startswith(capacity):
            counted = [entry for entry in sent if entry[1].startswith(capacity)]
            windows.append((60 / self._pacing.per_minute, 1, counted))
        return max(_room_after(now, *window) for window in windows)


class PacedTransport(httpx.AsyncBaseTransport):
    """A transport that sends each request once the run's pacer gives its user a turn.

    Args:
        inner: The transport that sends.
        pacer: The pacer every paced client of the run shares.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, pacer: Pacer) -> None:
        """Send through ``inner`` at the pace ``pacer`` sets."""
        self._inner = inner
        self._pacer = pacer

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Wait for the turn of the request's user, then send ``request``."""
        await self._pacer.wait_for_turn(request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        """Close the inner transport."""
        await self._inner.aclose()


def key_users(keys_file: KeysFile) -> dict[str, str]:
    """Return the user each key of the keys file acts as, by its ``Authorization`` value.

    A personal key acts as its owner's email and a service key as its group. A tenant's
    acting admin acts as that admin's email, which the acl.admin key shares.

    Args:
        keys_file: The keys of the last canary reset.

    Returns:
        The user of each corpus key and acting admin key.
    """
    users = {
        f"Bearer {keys_file.keys[key.name]}": key.email or key.group_names[0]
        for key in CANARY_CORPUS.keys
    }
    for admin in CANARY_CORPUS.admins:
        users[f"Bearer {keys_file.admin_keys[admin.tenant_id]}"] = admin.email
    return users


def _digest(authorization: str) -> str:
    """Return the SHA-256 digest that stands for an ``Authorization`` value."""
    return hashlib.sha256(authorization.encode()).hexdigest()


def _room_after(now: float, seconds: float, limit: int, sent: list[tuple[float, str]]) -> float:
    """Return how long until fewer than ``limit`` of ``sent`` lie in the last ``seconds``."""
    recent = sorted(at for at, _ in sent if now - at < seconds)
    if len(recent) < limit:
        return 0.0
    return recent[len(recent) - limit] + seconds - now
