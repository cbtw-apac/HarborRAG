"""API keys and access administration over the in-memory access store, for the app tests.

Every fixture builds its own store and keys, so a revoked key or a failing store never
reaches another test. ``canary_client`` serves the app over a canary world instead, the
embedded search world or the live one, optionally with a ``RecordingAccessTelemetry`` that
keeps each access decision. People are synthetic and use ``example.com``.

Typical usage example:

    access = access_fixture()
    response = client.get("/v1/me", headers=access.headers("hr.user"))
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Protocol

import pytest
from app_test_fixtures import MockAppService
from httpx import ASGITransport, AsyncClient, Response

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryCorpus,
    CanaryGrant,
    CanaryGroup,
    CanaryKey,
    CanaryTenant,
)
from harborrag_core.security.grants import CallerKind, GrantRole
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import AccessTelemetry, ContextCache, DecisionRecord
from harborrag_engine.security.access_admin_service import AccessAdminOptions, AccessAdminService
from harborrag_engine.security.access_service import AccessService, AccessServiceOptions
from harborrag_runtime.config.settings import RuntimeSettings

if TYPE_CHECKING:
    from harborrag_runtime.testing.acl_world import CanarySearchWorld
    from harborrag_runtime.testing.chat_fakes import FakeChatFacade, FakeRuntime

KEY_ENVIRONMENT = "dev"
"""Environment of every key; the app tests run with ``HARBORRAG_ENV=dev``."""
CANARY_CHAT_SETTINGS = RuntimeSettings(chat_retrieval_top_k=50, chat_retrieval_min_relevance=0)
"""Chat over the canary world keeps every passage, so an absence check never sees an empty prompt."""
FORBIDDEN = {"code": "forbidden", "message": "forbidden", "details": None}
"""The error envelope of a role too low, without its trace ID."""
NOT_FOUND = {"code": "not_found", "message": "not found", "details": None}
"""The error envelope of an item missing or outside the caller's grants, without its trace ID."""
_ADMIN_GROUPS = frozenset({"ACL-Admins", "Engineering"})
_ADMIN_KEYS = frozenset({"acl.admin", "eng.user", "nogroup.user"})
ADMIN_CORPUS = replace(
    CANARY_CORPUS,
    groups=tuple(group for group in CANARY_CORPUS.groups if group.name in _ADMIN_GROUPS),
    grants=tuple(grant for grant in CANARY_CORPUS.grants if grant.group_name in _ADMIN_GROUPS),
    keys=tuple(key for key in CANARY_CORPUS.keys if key.name in _ADMIN_KEYS),
    expected=(),
)
"""The canary resources with only a tenant admin, a reader and a key without groups.

The groups, grants and keys are the corpus's own, taken by name. Every other user, group
and grant is left for the admin API to create.
"""
KEY_FOR_ROLE: Mapping[str, str] = {
    "reader": "reader",
    "editor": "ingestor",
    "admin": "admin",
    "owner": "admin",
}
"""Role part of the ``tenant_roles_corpus`` key that holds each legacy role."""


@dataclass
class FakeMonotonic:
    """A monotonic clock that moves only when a test advances it.

    Attributes:
        now: Current reading, in seconds.
    """

    now: float = 0.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the clock forward by ``seconds``."""
        self.now += seconds


@dataclass(frozen=True)
class AccessFixture:
    """A permission store, the access service over it and the raw key of each key name.

    Attributes:
        store: In-memory permission store, with its failure and revocation controls.
        service: Access service the app under test checks keys with.
        keys: Raw key of each key name in the corpus; left out of the repr, so a failing
            assertion never prints a key.
        monotonic: Clock of the service's context cache.
    """

    store: InMemoryAccessStore
    service: AccessService
    keys: Mapping[str, str] = field(repr=False)
    monotonic: FakeMonotonic

    def headers(self, key_name: str, **extra: str) -> dict[str, str]:
        """Return the ``Authorization`` header of ``key_name``, plus any ``extra`` headers."""
        return {**bearer(self.keys[key_name]), **extra}

    def principal_id(self, key_name: str) -> str:
        """Return ``user:<id>``, the principal of the user who owns the personal key ``key_name``."""
        return f"user:{self.store.user_id(key_name)}"

    def admin_service(self, forget_key: Callable[[ApiKeyId], None]) -> AccessAdminService:
        """Return an access admin service whose reader and admin store are both ``store``.

        Args:
            forget_key: Drops a revoked key's cached contexts, as the app's lifespan passes it.

        Returns:
            A service that issues ``dev`` keys and audits into ``store``.
        """
        return AccessAdminService(
            self.store,
            self.store,
            AccessAdminOptions(environment=KEY_ENVIRONMENT),
            forget_key=forget_key,
        )


@dataclass
class RecordingAccessTelemetry:
    """Access telemetry that keeps everything the app gives it.

    Attributes:
        records: Decision records, in the order the requests ended.
        key_ids: Keys reported as identified, in order.
        lookups: Context lookups as cache result and seconds.
    """

    records: list[DecisionRecord] = field(default_factory=list)
    key_ids: list[ApiKeyId] = field(default_factory=list)
    lookups: list[tuple[ContextCache, float]] = field(default_factory=list)

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Keep the key ID."""
        self.key_ids.append(key_id)

    def record_decision(self, record: DecisionRecord) -> None:
        """Keep the record."""
        self.records.append(record)

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Keep the lookup."""
        self.lookups.append((cache, seconds))


@dataclass(frozen=True)
class StubAccessResources:
    """Stands in for the runtime's access resources: the fixture's service, nothing to open.

    Attributes:
        service: Access service the app puts on its state.
    """

    service: AccessService

    async def start(self) -> None:
        """Do nothing: no login to check."""

    async def aclose(self) -> None:
        """Do nothing: no engine to close."""


@dataclass(frozen=True)
class StubAccessAdminResources:
    """Stands in for the runtime's access admin resources: nothing to close.

    Attributes:
        service: Access admin service the app puts on its state.
    """

    service: AccessAdminService

    async def aclose(self) -> None:
        """Do nothing: no engine to close."""


class ServedWorld(Protocol):
    """A canary world the app is served over: the embedded search world or the live one."""

    @property
    def access(self) -> AccessService:
        """The access service the world's key check, access check and final check use."""
        ...

    def runtime(self, chat: FakeChatFacade) -> FakeRuntime:
        """Return a runtime handle whose retrieval and knowledge facades read the world."""
        ...


def access_fixture(corpus: CanaryCorpus = CANARY_CORPUS) -> AccessFixture:
    """Build a store from ``corpus`` and an access service over it with a fake clock."""
    store, keys = InMemoryAccessStore.from_corpus(corpus, environment=KEY_ENVIRONMENT)
    monotonic = FakeMonotonic()
    service = AccessService(
        store, AccessServiceOptions(environment=KEY_ENVIRONMENT), monotonic=monotonic
    )
    return AccessFixture(store, service, keys, monotonic)


def admin_fixture() -> AccessFixture:
    """Build the access fixture of ``ADMIN_CORPUS``, for the access admin routes."""
    return access_fixture(ADMIN_CORPUS)


def envelope(response: Response) -> dict[str, object]:
    """Return a response's error envelope without its trace ID."""
    error = dict(response.json()["error"])
    error.pop("trace_id")
    return error


def bearer(raw_key: str) -> dict[str, str]:
    """Return the ``Authorization`` header that presents ``raw_key``."""
    return {"Authorization": f"Bearer {raw_key}"}


def canary_admin(world: CanarySearchWorld) -> AccessAdminService:
    """Return an access admin service over the canary search world's own store.

    A key it revokes leaves ``world.access``'s cache at once.

    Args:
        world: An opened canary search world, read through its in-memory store.

    Returns:
        A service that issues ``dev`` keys and audits into ``world.store``.
    """
    return AccessAdminService(
        world.store,
        world.store,
        AccessAdminOptions(environment=KEY_ENVIRONMENT),
        forget_key=world.access.forget_key,
    )


@asynccontextmanager
async def canary_client(
    world: ServedWorld,
    service: MockAppService | None = None,
    *,
    admin: AccessAdminService,
    telemetry: AccessTelemetry | None = None,
) -> AsyncIterator[AsyncClient]:
    """Serve the app over a canary world, started in the caller's event loop.

    ``TestClient`` runs the app on a loop of its own, while the world's Qdrant and database
    clients belong to the loop that opened it, so the lifespan and the client run here.
    The key check uses ``world.access``, the access service the world's final check reads,
    the admin routes use ``admin``, and the app service searches and chats through the
    world's real retrieval facade. Chat keeps every passage retrieval returns, over one
    connection per corpus source. The patches are undone when the block exits.

    Args:
        world: An opened canary world, embedded or live.
        service: The app service to serve; a new one when ``None``.
        admin: The access admin service of the admin routes. A key it revokes must leave
            ``world.access``'s cache, as ``canary_admin`` and the live world's admin do.
        telemetry: Where the app sends each request's access decision; the process's
            shared access telemetry when ``None``.

    Yields:
        AsyncClient: A client of the started app; a request sends a key only in its headers.
    """
    from harborrag_runtime.testing.acl_world import canary_connection_catalog

    service = service or MockAppService()
    service.use_runtime(world.runtime(service.chat))
    service.catalog = canary_connection_catalog()
    service.tenant_projects = {
        tenant.tenant_id: {
            project.key
            for project in CANARY_CORPUS.projects
            if project.tenant_id == tenant.tenant_id
        }
        for tenant in CANARY_CORPUS.tenants
    }
    service.use_chat_settings(CANARY_CHAT_SETTINGS)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api_app, "select_app_service", lambda: (service, "test"))
        patch.setattr(api_app, "select_access_resources", lambda: StubAccessResources(world.access))
        patch.setattr(
            api_app,
            "select_access_admin_service",
            lambda *, forget_key: StubAccessAdminResources(admin),
        )
        app = create_fastapi_app(ApiSettings())
        if telemetry is not None:
            app.state.access_telemetry = telemetry
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                yield client


def tenant_roles_corpus(tenants: Sequence[str] = ("DEFAULT", "acme", "globex")) -> CanaryCorpus:
    """Return one group and one personal key per role in each tenant.

    In tenant ``T`` the group ``T-<role>`` holds ``<role>`` on the whole tenant, and the key
    ``T.<role>`` belongs to a user who is its only member.

    Args:
        tenants: Tenants to create.

    Returns:
        A corpus with no projects, sources or documents.
    """
    groups: list[CanaryGroup] = []
    grants: list[CanaryGrant] = []
    keys: list[CanaryKey] = []
    for tenant in tenants:
        for role in GrantRole:
            group = f"{tenant}-{role.value}"
            groups.append(CanaryGroup(group, tenant))
            grants.append(CanaryGrant(group, role, tenant))
            keys.append(
                CanaryKey(
                    f"{tenant}.{role.value}",
                    CallerKind.USER,
                    tenant,
                    (group,),
                    f"{tenant.lower()}.{role.value}@example.com",
                )
            )
    return CanaryCorpus(
        tenants=tuple(CanaryTenant(tenant) for tenant in tenants),
        projects=(),
        sources=(),
        groups=tuple(groups),
        grants=tuple(grants),
        keys=tuple(keys),
        documents=(),
        expected=(),
    )
