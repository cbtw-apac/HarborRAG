"""The canary worlds the root parity tests run on: embedded, live or a running stack.

Each world gives the tests one ``Surfaces``: both transports and the cache controls.
In-process worlds also give their access service, permission store and admin service, so
a test can count or break store reads. Opening a world writes only to its own disposable
database or memory, never to a shared one. A raw key or a URL that holds a password is
never printed.

Typical usage example:

    async with embedded_world(ManualClock()) as world:
        surfaces = InProcessSurfaces(world)
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from functools import cache, partial
from pathlib import Path
from typing import Protocol

import httpx
import sqlalchemy as sa
from acl_support import (
    INITIALIZE_REQUEST,
    KEY_ENVIRONMENT,
    MCP_REQUEST_HEADERS,
    CanaryWorld,
    ManualClock,
    mcp_client,
    raw_initialize,
    served_app,
    world_reader_services,
)
from app_test_access import canary_admin, canary_client
from e2e_stack import PacedTransport, Pacer, key_users, read_keys_file
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.schemas_access import AclGrantRow
from harborrag_adapters.repositories.vector.qdrant import QdrantVectorRepository
from harborrag_core.base import utc_now
from harborrag_core.ports.access import PermissionReader
from harborrag_core.schemas.ids import GroupId, TenantId, new_grant_id
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    TENANT_A,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef
from harborrag_core.testing.net_faults import CuttableTcpProxy
from harborrag_engine.security import AccessAdminService
from harborrag_engine.security.access_service import (
    MAX_CACHE_TTL,
    AccessService,
    AccessServiceOptions,
)
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_runtime.testing.acl_live_world import (
    CanaryEndpoints,
    LiveCanaryWorld,
    LiveWorldOptions,
    live_canary_world,
)
from harborrag_runtime.testing.acl_postgres import database_from_template, enable_search_login
from harborrag_runtime.testing.acl_world import CanarySearchWorld, canary_search_world
from harborrag_runtime.testing.canary_retrieval import evidence_points

from .parity_support import McpEndpoint, Served, Surfaces, WorldKind

ADMIN_KEY = "acl.admin"
"""The corpus key of CANARY-TENANT-A's tenant admin."""
STACK_REQUEST_SECONDS = 30.0
STACK_MCP_PACING_SECONDS = 0.15
"""The pause before each MCP request, which keeps a key under the server's 10 per second."""
STACK_TTL_MARGIN = timedelta(seconds=5)
STACK_POLL_SECONDS = 1.0
EXPIRY_LIFETIME = timedelta(hours=1)
"""The shortest key lifetime the admin service issues, which a live world's clock outruns."""


class InProcessWorld(Protocol):
    """A canary world this process serves: the embedded search world or the live one."""

    @property
    def kind(self) -> WorldKind:
        """Which world it is."""
        ...

    @property
    def world(self) -> CanaryWorld:
        """The world's access service and readers."""
        ...

    @property
    def reader(self) -> PermissionReader:
        """The permission store the key check, the access check and the final check read."""
        ...

    @property
    def admin(self) -> AccessAdminService:
        """The admin service of the admin routes, whose key revocations leave the cache at once."""
        ...

    @property
    def keys(self) -> Mapping[str, str]:
        """The raw key of each corpus key, by key name."""
        ...

    @property
    def project_ids(self) -> Mapping[str, str]:
        """The ID of each corpus project, by project key."""
        ...

    @property
    def source_ids(self) -> Mapping[str, str]:
        """The ID of each corpus source, by source key."""
        ...

    @property
    def clock(self) -> ManualClock:
        """The clock of the access cache, which only a test advances."""
        ...

    def retrieval_reads(self) -> int:
        """Return how many query embeddings and recorded Qdrant reads the retrieval made."""
        ...

    def reset_recorders(self) -> None:
        """Empty the world's recorders, as each test of a shared world needs."""
        ...

    def store_down(self) -> AbstractAsyncContextManager[None]:
        """Make every read of the permission store fail as an outage, inside the block."""
        ...

    async def grant_every_tenant(self, group_id: GroupId) -> None:
        """Give a group of CANARY-TENANT-A a reader grant over every tenant, past the admin checks."""
        ...

    async def expired_key(self) -> str:
        """Return the raw key of a CANARY-TENANT-A service key that has expired."""
        ...

    async def point_count(self, tenant_id: str) -> int:
        """Return how many points the tenant's evidence collection holds."""
        ...


@dataclass(frozen=True)
class EmbeddedWorld:
    """The embedded canary search world, over the in-memory permission store.

    Attributes:
        search_world: The opened world.
        clock: The clock its access cache was opened with.
        kind: Always ``EMBEDDED``.
    """

    search_world: CanarySearchWorld
    clock: ManualClock
    kind: WorldKind = WorldKind.EMBEDDED

    @property
    def world(self) -> CanaryWorld:
        """The world's access service and readers."""
        return self.search_world

    @property
    def reader(self) -> PermissionReader:
        """The in-memory store every check reads."""
        return self.search_world.store

    @property
    def admin(self) -> AccessAdminService:
        """An admin service over the in-memory store."""
        return canary_admin(self.search_world)

    @property
    def keys(self) -> Mapping[str, str]:
        """The raw key of each corpus key, by key name."""
        return self.search_world.keys

    @property
    def project_ids(self) -> Mapping[str, str]:
        """The derived ID of each corpus project."""
        return {
            project.key: str(canary_project_id(project.key)) for project in CANARY_CORPUS.projects
        }

    @property
    def source_ids(self) -> Mapping[str, str]:
        """The derived ID of each corpus source."""
        return {source.key: str(canary_source_id(source.key)) for source in CANARY_CORPUS.sources}

    def retrieval_reads(self) -> int:
        """Return how many query embeddings and Qdrant point reads the retrieval made."""
        return len(self.search_world.embed_requests) + len(self.search_world.raw_calls)

    def reset_recorders(self) -> None:
        """Empty the world's Qdrant calls, drops, embeddings and store call counts."""
        self.search_world.reset_recorders()

    @asynccontextmanager
    async def store_down(self) -> AsyncIterator[None]:
        """Make the in-memory store fail every read inside the block."""
        self.search_world.store.fail = True
        try:
            yield
        finally:
            self.search_world.store.fail = False

    async def grant_every_tenant(self, group_id: GroupId) -> None:
        """Seed the reader grant over every tenant into the in-memory store."""
        target = ResourceRef(TenantId(TENANT_A), all_tenants=True)
        self.search_world.store.seed_grant(
            Grant(new_grant_id(), group_id, target, GrantRole.READER)
        )

    async def expired_key(self) -> str:
        """Return the workflow service's key, made to expire a day ago in the store."""
        name = "workflow.service"
        self.search_world.store.set_key_expiry(name, utc_now() - timedelta(days=1))
        return self.search_world.keys[name]

    async def point_count(self, tenant_id: str) -> int:
        """Return how many points the tenant's evidence collection holds.

        Each page read is recorded in the world's Qdrant calls, like any other read.
        """
        vectors = self.search_world.retrieval.vector_repository
        assert isinstance(vectors, QdrantVectorRepository)
        return len(await evidence_points(vectors, tenant_id))


@dataclass(frozen=True)
class LiveWorld:
    """The live canary world, its search login behind a proxy a test can cut.

    Attributes:
        live_world: The opened world.
        clock: The wall and monotonic clock both of its services read.
        proxy: The proxy in front of the search login.
        owner_url: The world's database as its owner; holds a password.
        kind: Always ``LIVE``.
    """

    live_world: LiveCanaryWorld
    clock: ManualClock
    proxy: CuttableTcpProxy
    owner_url: str = field(repr=False)
    kind: WorldKind = WorldKind.LIVE

    @property
    def world(self) -> CanaryWorld:
        """The world's access service and readers."""
        return self.live_world

    @property
    def reader(self) -> PermissionReader:
        """The SQL permission reader on the search login."""
        return self.live_world.reader

    @property
    def admin(self) -> AccessAdminService:
        """The admin service on the owner login."""
        return self.live_world.admin

    @property
    def keys(self) -> Mapping[str, str]:
        """The raw key of each corpus key, from the last reset."""
        return {name: key.get_secret_value() for name, key in self.live_world.keys.items()}

    @property
    def project_ids(self) -> Mapping[str, str]:
        """The ID the sink gave each corpus project."""
        return {key: str(value) for key, value in self.live_world.last_reset.project_ids.items()}

    @property
    def source_ids(self) -> Mapping[str, str]:
        """The ID the sink gave each corpus source."""
        return {key: str(value) for key, value in self.live_world.last_reset.source_ids.items()}

    def retrieval_reads(self) -> int:
        """Return how many query embeddings the retrieval made, as no Qdrant read is recorded."""
        return len(self.live_world.embed.requests)

    def reset_recorders(self) -> None:
        """Empty the world's drops, embeddings and parse count."""
        self.live_world.reset_recorders()

    @asynccontextmanager
    async def store_down(self) -> AsyncIterator[None]:
        """Cut the search login's connections inside the block, and restore them after."""
        await self.proxy.cut()
        try:
            yield
        finally:
            await self.proxy.restore()

    async def grant_every_tenant(self, group_id: GroupId) -> None:
        """Insert the reader grant over every tenant on the owner login."""
        owner = create_control_plane_engine(self.owner_url, poolclass=NullPool)
        try:
            async with owner.begin() as connection:
                await connection.execute(
                    sa.insert(AclGrantRow).values(
                        grant_id=new_grant_id(),
                        group_id=group_id,
                        tenant_id=TENANT_A,
                        project_id=None,
                        source_id=None,
                        all_tenants=True,
                        role=GrantRole.READER.value,
                        created_at=self.clock.wall(),
                        created_by="system:acl-parity-test",
                    )
                )
        finally:
            await owner.dispose()

    async def expired_key(self) -> str:
        """Issue the workflow service a key of the shortest lifetime, then outrun it."""
        actor = await self.live_world.caller(ADMIN_KEY)
        service = await self.live_world.caller("workflow.service")
        owner = Caller(CallerKind.SERVICE, service.caller.id, TenantId(TENANT_A))
        issued = await self.admin.issue_key(
            actor,
            owner=owner,
            name=f"parity-expired-{secrets.token_hex(4)}",
            lifetime=EXPIRY_LIFETIME,
        )
        self.clock.advance(EXPIRY_LIFETIME.total_seconds() + 1)
        return issued.raw_key

    async def point_count(self, tenant_id: str) -> int:
        """Return how many points the tenant's evidence collection holds."""
        return await self.live_world.point_count(tenant_id)


class InProcessSurfaces:
    """Both transports served by this process over an embedded or a live world.

    Args:
        world: The world both transports read.
    """

    def __init__(self, world: InProcessWorld) -> None:
        self.world = world

    def __repr__(self) -> str:
        """Name the world's kind, and no key."""
        return f"InProcessSurfaces(kind={self.world.kind.value})"

    @property
    def kind(self) -> WorldKind:
        """Which world it is."""
        return self.world.kind

    @property
    def keys(self) -> Mapping[str, str]:
        """The raw key of each corpus key, by key name."""
        return self.world.keys

    @property
    def admin_key(self) -> str:
        """The raw key of acl.admin, CANARY-TENANT-A's tenant admin."""
        return self.world.keys[ADMIN_KEY]

    @property
    def project_ids(self) -> Mapping[str, str]:
        """The ID of each corpus project, by project key."""
        return self.world.project_ids

    @property
    def source_ids(self) -> Mapping[str, str]:
        """The ID of each corpus source, by source key."""
        return self.world.source_ids

    @asynccontextmanager
    async def serve(self) -> AsyncIterator[Served]:
        """Start the app and the reader MCP server over the world, in the caller's loop.

        The MCP server checks keys through an access service of its own, over the same
        permission store and clock. On a stack it is another process, so a key the API
        revokes stays in its cache until the cached context expires.
        """
        access = AccessService(
            self.world.reader,
            AccessServiceOptions(
                environment=KEY_ENVIRONMENT, cache_ttl=self.world.world.access.cache_ttl
            ),
            clock=self.world.clock.wall,
            monotonic=self.world.clock.monotonic,
        )
        tools = build_reader_tool_catalog(
            world_reader_services(self.world.world), KnowledgeReferenceStore()
        )
        app, _ = served_app(access, tools=tools)
        async with (
            canary_client(self.world.world, admin=self.world.admin) as http,
            app.router.lifespan_context(app),
        ):
            yield Served(http, McpEndpoint(partial(mcp_client, app), partial(raw_initialize, app)))

    async def past_ttl(self, settled: Callable[[], Awaitable[bool]], *, what: str) -> None:
        """Advance the cache clock past the access cache time, then check ``settled`` once."""
        cache_ttl = self.world.world.access.cache_ttl
        self.world.clock.advance(cache_ttl.total_seconds() + 1)
        assert await settled(), f"{what} did not happen after the {cache_ttl} a key is cached"

    async def point_count(self, tenant_id: str) -> int:
        """Return how many points the tenant's evidence collection holds."""
        return await self.world.point_count(tenant_id)


@dataclass(frozen=True)
class StackConfig:
    """A running stack and the keys ``harborrag acl canary-reset --yes`` wrote for it.

    Attributes:
        api_url: The API's base URL.
        mcp_url: The MCP endpoint's URL.
        keys: The raw key of each corpus key.
        admin_keys: The raw key of each tenant's acting admin, by tenant ID.
        project_ids: The ID of each corpus project.
        source_ids: The ID of each corpus source.
        pacer: Holds each user's HTTP requests under the API's rate limits.
    """

    api_url: str
    mcp_url: str
    keys: Mapping[str, str] = field(repr=False)
    admin_keys: Mapping[str, str] = field(repr=False)
    project_ids: Mapping[str, str]
    source_ids: Mapping[str, str]
    pacer: Pacer = field(repr=False)


@cache
def read_stack_config(api_url: str, mcp_url: str, keys_file: Path) -> StackConfig:
    """Read the stack's keys file and return the stack's configuration.

    A stack is read once per process. Every world of a run then shares one pacer, as the
    API counts a user's requests across the tests that send them.

    Args:
        api_url: The API's base URL.
        mcp_url: The MCP endpoint's URL.
        keys_file: The keys file the canary reset wrote.

    Returns:
        The URLs, the keys, the IDs and the pacer.

    Raises:
        ValueError: The file is not a keys file of this corpus, or it has expired.
    """
    read = read_keys_file(keys_file)
    return StackConfig(
        api_url=api_url,
        mcp_url=mcp_url,
        keys=read.keys,
        admin_keys=read.admin_keys,
        project_ids=read.corpus_ids.project_ids,
        source_ids=read.corpus_ids.source_ids,
        pacer=Pacer(users=key_users(read)),
    )


class StackSurfaces:
    """Both transports of a running stack, paced under its rate limits.

    Args:
        config: The stack's URLs, keys and IDs.
    """

    def __init__(self, config: StackConfig) -> None:
        self._config = config

    def __repr__(self) -> str:
        """Name the stack's URLs, and no key."""
        return f"StackSurfaces(api_url={self._config.api_url}, mcp_url={self._config.mcp_url})"

    @property
    def kind(self) -> WorldKind:
        """Always ``STACK``."""
        return WorldKind.STACK

    @property
    def keys(self) -> Mapping[str, str]:
        """The raw key of each corpus key, by key name."""
        return self._config.keys

    @property
    def admin_key(self) -> str:
        """The raw key of CANARY-TENANT-A's acting admin."""
        return self._config.admin_keys[TENANT_A]

    @property
    def project_ids(self) -> Mapping[str, str]:
        """The ID of each corpus project, by project key."""
        return self._config.project_ids

    @property
    def source_ids(self) -> Mapping[str, str]:
        """The ID of each corpus source, by source key."""
        return self._config.source_ids

    @asynccontextmanager
    async def serve(self) -> AsyncIterator[Served]:
        """Open a client of the stack's API, with MCP sessions opened per ``session`` call."""
        endpoint = McpEndpoint(
            partial(_stack_client, self._config.mcp_url),
            partial(_stack_initialize, self._config.mcp_url),
        )
        async with httpx.AsyncClient(
            base_url=self._config.api_url,
            timeout=STACK_REQUEST_SECONDS,
            transport=PacedTransport(httpx.AsyncHTTPTransport(), self._config.pacer),
        ) as http:
            yield Served(http, endpoint, mcp_pacing=STACK_MCP_PACING_SECONDS)

    async def past_ttl(self, settled: Callable[[], Awaitable[bool]], *, what: str) -> None:
        """Poll ``settled`` until it holds or the longest cache time and a margin have passed.

        The stack's own cache time cannot be read from here, so the wait allows
        ``MAX_CACHE_TTL``, which no stack can pass, as the HTTP suites do. An answer that
        comes after the wait is over fails, whatever it shows.
        """
        deadline = time.monotonic() + (MAX_CACHE_TTL + STACK_TTL_MARGIN).total_seconds()
        while True:
            holds = await settled()
            assert time.monotonic() <= deadline, (
                f"{what} did not happen within the {MAX_CACHE_TTL} a stack may cache a key "
                f"and {STACK_TTL_MARGIN} more"
            )
            if holds:
                return
            await asyncio.sleep(STACK_POLL_SECONDS)

    async def point_count(self, tenant_id: str) -> int | None:
        """Return ``None``: this suite reads no store of the stack, only its two transports.

        Counting the stack's points would need its Qdrant URL, collection namespace and API
        key from the checkout's settings. The HTTP demo's revocation test counts them.
        """
        del tenant_id
        return None


@asynccontextmanager
async def _stack_client(
    url: str, authorization: str | None
) -> AsyncIterator[Client[StreamableHttpTransport]]:
    """Open an MCP client session on the stack's endpoint."""
    headers = {} if authorization is None else {"Authorization": authorization}
    async with Client(StreamableHttpTransport(url, headers=headers)) as client:
        yield client


async def _stack_initialize(url: str, authorization: str | None) -> httpx.Response:
    """Send one raw ``initialize`` request to the stack's MCP endpoint."""
    headers = dict(MCP_REQUEST_HEADERS)
    if authorization is not None:
        headers["Authorization"] = authorization
    async with httpx.AsyncClient(timeout=STACK_REQUEST_SECONDS) as client:
        return await client.post(url, headers=headers, json=INITIALIZE_REQUEST)


@dataclass(frozen=True)
class LiveServices:
    """The disposable services a live world runs on.

    Attributes:
        qdrant_url: The disposable Qdrant.
        postgres_admin_url: The disposable PostgreSQL, as a login that may create databases;
            holds a password.
        postgres_template: The migrated template each world's database copies.
    """

    qdrant_url: str
    postgres_admin_url: str = field(repr=False)
    postgres_template: str


@asynccontextmanager
async def embedded_world(clock: ManualClock) -> AsyncIterator[EmbeddedWorld]:
    """Open the embedded canary search world, its access cache on ``clock``."""
    async with canary_search_world(monotonic=clock.monotonic) as opened:
        yield EmbeddedWorld(opened, clock)


@asynccontextmanager
async def live_world(services: LiveServices, clock: ManualClock) -> AsyncIterator[LiveWorld]:
    """Reset the corpus into a fresh copy of the template and open the live world on it.

    The search login is reached through a proxy, so ``store_down`` is a real outage. Both
    of the world's services read ``clock``, so advancing it expires cached contexts and
    keys. The copy is dropped on exit.

    Args:
        services: The disposable PostgreSQL and Qdrant.
        clock: The clock of the world's access and admin services.

    Yields:
        LiveWorld: The world after its first reset.
    """
    async with database_from_template(
        services.postgres_admin_url, services.postgres_template
    ) as owner_url:
        search_url = await enable_search_login(owner_url)
        login = sa.make_url(search_url)
        assert login.host is not None
        assert login.port is not None
        async with CuttableTcpProxy(login.host, login.port) as proxy:
            endpoints = CanaryEndpoints(
                owner_url=owner_url,
                search_url=proxy.url_for(search_url),
                qdrant_url=services.qdrant_url,
            )
            options = LiveWorldOptions(monotonic=clock.monotonic, clock=clock.wall)
            async with live_canary_world(endpoints, options=options) as opened:
                yield LiveWorld(opened, clock, proxy, owner_url)


@asynccontextmanager
async def store_down(world: InProcessWorld) -> AsyncIterator[None]:
    """Break the world's permission store and expire every cached context, inside the block.

    A warm cache would let a key whose scope needs no lookup pass the outage, so the
    cache clock moves past the cache time right after the cut.

    Args:
        world: The in-process world to break.

    Yields:
        None: Control while the store is down.
    """
    async with world.store_down():
        world.clock.advance(world.world.access.cache_ttl.total_seconds() + 1)
        yield


def in_process(surfaces: Surfaces) -> InProcessWorld:
    """Return the world behind in-process surfaces, which a stack does not have."""
    assert isinstance(surfaces, InProcessSurfaces), surfaces.kind
    return surfaces.world
