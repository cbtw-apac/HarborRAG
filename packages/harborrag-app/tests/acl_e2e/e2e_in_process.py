"""The app served in this process over the live canary world, behind proxies a test can cut.

The world resets the canary corpus into a fresh copy of the migrated PostgreSQL template
and the disposable Qdrant. Its key check reads through the search login, behind one proxy,
and every search reads Qdrant behind another. The admin service and the control plane use
the owner login, which is never cut. Every other endpoint the app could reach is a closed
port on 127.0.0.1, so no request leaves for a development stack. Each URL carries a
password and is never printed.

Typical usage example:

    async with in_process_target(services, folder) as target:
        response = await target.client("eng.user").get("/v1/me")
"""

from __future__ import annotations

import asyncio
import secrets
import socket
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import httpx
import pytest
from app_test_access import StubAccessAdminResources, StubAccessResources
from e2e_target import CorpusIds, Credentials, E2eEndpoint, E2eMode, E2eTarget
from fastapi import FastAPI
from pydantic import SecretStr

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.models.embed import EmbeddingInput
from harborrag_core.security.access_admin import AuditAction
from harborrag_core.testing.net_faults import CuttableTcpProxy
from harborrag_engine.security.access_admin_service import AccessAdminService
from harborrag_runtime.application.composition.factories import AppServiceFactories
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.composition.control_plane import CompositionRoot
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.sdk import HarborRAG
from harborrag_runtime.testing.acl_live_world import (
    CanaryEndpoints,
    LiveCanaryWorld,
    LiveWorldOptions,
    live_canary_world,
)
from harborrag_runtime.testing.acl_postgres import database_from_template, enable_search_login
from harborrag_runtime.testing.chat_fakes import ChatScript, FakeChatFacade

IN_PROCESS_CACHE_TTL = timedelta(seconds=2)
"""How long the in-process key check reuses a resolved context."""
BASE_URL = "http://testserver"
OPS_PORT = 9465
"""The ops port the in-process app serves ``/metrics`` on; ASGI reads it from the URL."""
METRICS_SCRAPE_TOKEN = secrets.token_urlsafe(32)
"""The in-process app's scrape token, made at import and never printed."""
UNLIMITED_RATE = 10_000
"""A rate no in-process run reaches, per second or per minute; one test lowers it."""
CHAT_ANSWER = "Three notes [1] [2] [3]"
"""What the chat model double answers, citing the first three passages.

Without passages the invented markers are dropped and the words are left.
"""
REMOVED_VARIABLES = (
    "OPENAI_API_KEY",
    "HARBORRAG_CHAT_API_KEY",
    "HARBORRAG_EMBEDDING_API_KEY",
    "HARBORRAG_REDIS_URL",
    "HARBORRAG_API_CAPACITY_REDIS_URL",
    "HARBORRAG_ACCESS_SEARCH_DB_URL",
    "HARBORRAG_LOCAL_SOURCE_ROOT",
    "HARBORRAG_TENANT_ID",
    "HARBORRAG_INGESTION_TENANT_ID",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
)
"""Variables a developer's shell may export that would reach another service or tenant.

The OTLP endpoint alone turns on the telemetry export ``create_fastapi_app`` installs, and
the headers carry the collector's credentials, so building the app installs no exporter.
"""


@dataclass(frozen=True)
class LiveServices:
    """The disposable services an in-process target runs on.

    Attributes:
        postgres_admin_url: A login that may create databases; holds a password.
        postgres_template: The migrated template database each target copies.
        qdrant_url: The disposable Qdrant server.
    """

    postgres_admin_url: str
    postgres_template: str
    qdrant_url: str


@dataclass(frozen=True)
class InProcessStores:
    """The live world under the in-process app, the app itself and the two proxies.

    Attributes:
        app: The started app.
        world: The live canary world the app serves.
        chat: The chat model double every chat turn calls.
        postgres: The proxy in front of the search login.
        qdrant: The proxy in front of Qdrant.
        environment: Each variable a test of the target sets, or ``None`` to unset it.
    """

    app: FastAPI
    world: LiveCanaryWorld
    chat: FakeChatFacade
    postgres: CuttableTcpProxy
    qdrant: CuttableTcpProxy
    environment: Mapping[str, str | None]

    async def point_count(self, tenant_id: str) -> int:
        """Return how many evidence points the tenant's collection holds."""
        return await self.world.point_count(tenant_id)

    async def sample_vector(self, tenant_id: str) -> tuple[str, tuple[float, ...]]:
        """Return the ID and dense vector of the tenant's point with the lowest ID."""
        return await self.world.sample_vector(tenant_id)

    async def audit_count(self, action: str | None = None) -> int:
        """Return how many audit rows hold ``action``, or all of them for ``None``."""
        return await self.world.audit_count(None if action is None else AuditAction(action))

    @asynccontextmanager
    async def postgres_stopped(self) -> AsyncIterator[None]:
        """Cut the search login for the block, then restore it."""
        await self.postgres.cut()
        try:
            yield
        finally:
            await self.postgres.restore()

    @asynccontextmanager
    async def qdrant_stopped(self) -> AsyncIterator[None]:
        """Cut Qdrant for the block, then restore it."""
        await self.qdrant.cut()
        try:
            yield
        finally:
            await self.qdrant.restore()

    def embedded_inputs(self) -> Sequence[EmbeddingInput]:
        """Return all embedding inputs, including any token sequences."""
        return list(self.world.embed.inputs)

    @contextmanager
    def rate_limited(self, per_second: int) -> Iterator[None]:
        """Lower the app's per-caller rate on ``/v1`` for the block, with fresh windows."""
        app = self.app
        settings, limiter = app.state.settings, app.state.rate_limiter
        app.state.settings = settings.model_copy(update={"http_rate_default": per_second})
        app.state.rate_limiter = type(limiter)()
        try:
            yield
        finally:
            app.state.settings, app.state.rate_limiter = settings, limiter


def in_process_stores(target: E2eTarget) -> InProcessStores:
    """Return the in-process stores of ``target``, or skip a test that needs them on a stack."""
    stores = target.stores
    if not isinstance(stores, InProcessStores):
        pytest.skip("in process only: this check needs the app and the world in this process")
    return stores


@contextmanager
def closed_port() -> Iterator[int]:
    """Hold a port on 127.0.0.1 that refuses every connection, for the block."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        yield int(held.getsockname()[1])


def _environment(
    folder: Path, *, owner_url: str, qdrant_url: str, closed: int
) -> dict[str, str | None]:
    """Return the variables that point every endpoint at the world's services or a closed port.

    ``None`` unsets a variable a developer's shell may export. The control database is the
    world's own, so the app is composed over it whatever a developer's shell names.
    """
    closed_url = f"http://127.0.0.1:{closed}"
    values: dict[str, str | None] = dict.fromkeys(REMOVED_VARIABLES)
    values.update(
        {
            "HARBORRAG_ENV": "dev",
            "HARBORRAG_HOST": "127.0.0.1",
            "HARBORRAG_SECRETS_ENCRYPTION_KEY": secrets.token_hex(32),
            "HARBORRAG_CONTROL_DB_URL": owner_url,
            "HARBORRAG_CONNECTOR_CONFIG_PATH": str(folder / "absent-connectors.yaml"),
            "HARBORRAG_SETTINGS_SEED_PATH": str(folder / "absent-settings.yaml"),
            "HARBORRAG_SCHEDULE_CONFIG_PATH": str(folder / "absent-schedules.yaml"),
            "HARBORRAG_PARSER_CONFIG_PATH": str(folder / "absent-parsers.yaml"),
            "HARBORRAG_TEMPORAL_TARGET": f"127.0.0.1:{closed}",
            "HARBORRAG_QDRANT_URL": qdrant_url,
            "HARBORRAG_QDRANT_PREFER_GRPC": "false",
            "HARBORRAG_FALKORDB_HOST": "127.0.0.1",
            "HARBORRAG_FALKORDB_PORT": str(closed),
            "HARBORRAG_OBJECT_STORE_ENDPOINT_URL": closed_url,
            "HARBORRAG_OCR_SERVER_URL": "",
        }
    )
    return values


def apply_environment(patch: pytest.MonkeyPatch, environment: Mapping[str, str | None]) -> None:
    """Set or unset each variable of ``environment`` through ``patch``."""
    for name, value in environment.items():
        if value is None:
            patch.delenv(name, raising=False)
        else:
            patch.setenv(name, value)


def _serve(patch: pytest.MonkeyPatch, service: AppService, world: LiveCanaryWorld) -> FastAPI:
    """Build the app whose lifespan serves ``service`` and the world's access services.

    The admin service the world built already drops a revoked key from ``world.access``,
    which is the ``forget_key`` the lifespan passes, so it is served as built.
    """

    def admin_service(*, forget_key: object) -> StubAccessAdminResources:
        """Serve the world's admin service, refusing any other access service's ``forget_key``."""
        if forget_key != world.access.forget_key:
            raise AssertionError("the lifespan passed another access service's forget_key")
        admin: AccessAdminService = world.admin
        return StubAccessAdminResources(admin)

    patch.setattr(api_app, "select_app_service", lambda: (service, "e2e"))
    patch.setattr(api_app, "select_access_resources", lambda: StubAccessResources(world.access))
    patch.setattr(api_app, "select_access_admin_service", admin_service)
    settings = ApiSettings(
        ops_port=OPS_PORT,
        metrics_scrape_token=SecretStr(METRICS_SCRAPE_TOKEN),
        http_rate_default=UNLIMITED_RATE,
        http_rate_chat=UNLIMITED_RATE,
        api_requests_per_minute=UNLIMITED_RATE,
        api_requests_per_minute_per_user=UNLIMITED_RATE,
        api_requests_per_minute_per_tenant=UNLIMITED_RATE,
    )
    return create_fastapi_app(settings)


async def _app_service(owner_url: str, world: LiveCanaryWorld, chat: FakeChatFacade) -> AppService:
    """Compose the real application service over the world's control database."""
    settings = RuntimeSettings(
        control_db_url=SecretStr(owner_url),
        chat_retrieval_top_k=50,
        chat_retrieval_min_relevance=0,
        access_cache_ttl_seconds=int(IN_PROCESS_CACHE_TTL.total_seconds()),
    )
    composition = await asyncio.to_thread(CompositionRoot.production, settings)
    # The factory requires the concrete SDK. The canary double supplies only the
    # chat, retrieval, knowledge and configuration interfaces these routes use.
    runtime = cast(HarborRAG, world.runtime(chat))
    return AppService(
        composition,
        settings,
        factories=AppServiceFactories(retrieval_runtime=lambda _settings, _access: runtime),
    )


def service_proxy(url: str) -> CuttableTcpProxy:
    """Return a proxy to the host and port of ``url``, not yet started."""
    parts = urlsplit(url)
    if parts.hostname is None or parts.port is None:
        raise ValueError("a live service URL names no host and port")
    return CuttableTcpProxy(parts.hostname, parts.port)


@asynccontextmanager
async def in_process_target(services: LiveServices, folder: Path) -> AsyncIterator[E2eTarget]:
    """Serve the app over a fresh live canary world and yield the target that reaches it.

    Args:
        services: The disposable PostgreSQL and Qdrant.
        folder: A folder of the session's own, for files the app must not find.

    Yields:
        E2eTarget: The target, after its references were looked up.
    """
    async with AsyncExitStack() as stack:
        owner_url = await stack.enter_async_context(
            database_from_template(services.postgres_admin_url, services.postgres_template)
        )
        search_url = await enable_search_login(owner_url)
        postgres = await stack.enter_async_context(service_proxy(search_url))
        qdrant = await stack.enter_async_context(service_proxy(services.qdrant_url))
        qdrant_url = qdrant.url_for(services.qdrant_url)
        closed = stack.enter_context(closed_port())
        environment = _environment(
            folder, owner_url=owner_url, qdrant_url=qdrant_url, closed=closed
        )
        world = await stack.enter_async_context(
            live_canary_world(
                CanaryEndpoints(owner_url, postgres.url_for(search_url), qdrant_url),
                options=LiveWorldOptions(cache_ttl=IN_PROCESS_CACHE_TTL),
            )
        )
        chat = FakeChatFacade(ChatScript(answer=CHAT_ANSWER))
        with pytest.MonkeyPatch.context() as patch:
            apply_environment(patch, environment)
            app = _serve(patch, await _app_service(owner_url, world, chat), world)
            await stack.enter_async_context(app.router.lifespan_context(app))
        stores = InProcessStores(app, world, chat, postgres, qdrant, environment)
        target = E2eTarget(
            E2eMode.IN_PROCESS,
            Credentials(
                {name: key.get_secret_value() for name, key in world.keys.items()},
                {tenant: key.get_secret_value() for tenant, key in world.admin_keys.items()},
            ),
            CorpusIds(
                {key: str(value) for key, value in world.last_reset.project_ids.items()},
                {key: str(value) for key, value in world.last_reset.source_ids.items()},
            ),
            E2eEndpoint(BASE_URL, lambda: httpx.ASGITransport(app=app), IN_PROCESS_CACHE_TTL),
            stores,
        )
        stack.push_async_callback(target.aclose)
        await target.look_up_references()
        yield target
