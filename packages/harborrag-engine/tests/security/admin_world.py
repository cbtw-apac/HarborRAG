"""An admin service and an access service over one in-memory store, for the admin tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.schemas.ids import GrantId, SourceId, TenantId
from harborrag_core.security.access_admin import AdminPage, IssuedKey
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    CBTW,
    PROJECT_A,
    canary_project_id,
)
from harborrag_core.security.grants import CallerAccess, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import AuditEntry, InMemoryAccessStore
from harborrag_engine.security import (
    DEFAULT_ADMIN_GROUP,
    AccessAdminOptions,
    AccessAdminService,
    AccessService,
    AccessServiceOptions,
    BootstrapRequest,
    BootstrapResult,
)

from .fake_clock import FakeClock

TENANT = TenantId(CBTW)
BOOTSTRAP_EMAIL = "acl.admin@example.com"
BOOTSTRAP_OPERATOR = "ops.engineer"


@dataclass(frozen=True)
class AdminWorld:
    """One store behind an access service and an admin service that share a clock.

    Attributes:
        store: In-memory permission store, used as both ports.
        raw_keys: Raw key of each corpus key name.
        clock: Clock of both services.
        access: Access service whose ``forget_key`` the admin service calls.
        admin: Admin service under test.
        environment: Environment both services issue and accept keys for.
    """

    store: InMemoryAccessStore
    raw_keys: Mapping[str, str]
    clock: FakeClock
    access: AccessService
    admin: AccessAdminService
    environment: str

    async def actor(self, key_name: str) -> CallerAccess:
        """Return the context of a corpus key, through the access service's cache."""
        return await self.access.context_for_key(self.raw_keys[key_name])

    def fresh_access(self) -> AccessService:
        """Return a new access service with an empty cache, like another process."""
        return AccessService(
            self.store,
            AccessServiceOptions(environment=self.environment),
            clock=self.clock.wall,
            monotonic=self.clock.monotonic,
        )


def build_world(
    store: InMemoryAccessStore,
    raw_keys: Mapping[str, str] | None = None,
    *,
    environment: str = "dev",
) -> AdminWorld:
    """Wire an access service and an admin service over ``store``."""
    clock = FakeClock()
    access = AccessService(
        store,
        AccessServiceOptions(environment=environment),
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    admin = AccessAdminService(
        store,
        store,
        AccessAdminOptions(environment=environment),
        forget_key=access.forget_key,
        clock=clock.wall,
    )
    return AdminWorld(store, dict(raw_keys or {}), clock, access, admin, environment)


def corpus_world(environment: str = "dev") -> AdminWorld:
    """Return a world over the whole canary corpus, keys issued at the clock's start."""
    store, raw_keys = InMemoryAccessStore.from_corpus(
        CANARY_CORPUS, environment=environment, issued_at=CANARY_ISSUED_AT
    )
    return build_world(store, raw_keys, environment=environment)


def bootstrap_request() -> BootstrapRequest:
    """Return the request that makes ``acl.admin@example.com`` the canary tenant's first admin."""
    return BootstrapRequest(
        tenant_id=TENANT,
        email=BOOTSTRAP_EMAIL,
        display_name="ACL Admin",
        operator=BOOTSTRAP_OPERATOR,
        key_name="first-admin",
        lifetime=timedelta(days=7),
    )


async def deliver_nowhere(issued: IssuedKey) -> None:
    """Accept a bootstrap key and keep it nowhere, as a test that ignores the secret does."""


async def bootstrap(world: AdminWorld, *, group_name: str = DEFAULT_ADMIN_GROUP) -> BootstrapResult:
    """Make ``acl.admin@example.com`` the first admin of the canary tenant."""
    return await world.admin.bootstrap_admin(
        replace(bootstrap_request(), group_name=group_name), deliver=deliver_nowhere
    )


@dataclass(frozen=True)
class StoreState:
    """What a refused change must leave untouched.

    Attributes:
        rows: Row count of each access table.
        audit: Audit entries, oldest first.
    """

    rows: Mapping[str, int]
    audit: tuple[AuditEntry, ...]


def store_state(store: InMemoryAccessStore) -> StoreState:
    """Capture the row counts and the audit list of ``store``."""
    return StoreState(dict(store.row_counts()), tuple(store.audit))


async def grant_of(store: InMemoryAccessStore, group_name: str, source_id: SourceId) -> GrantId:
    """Return the ID of the grant ``group_name`` holds on one source of the canary tenant."""
    page = await store.list_grants(
        TENANT, group_id=store.group_id(group_name), limit=100, after=None
    )
    return next(grant.grant_id for grant in page.items if grant.target.source_id == source_id)


async def project_a_admin(world: AdminWorld) -> CallerAccess:
    """Make ``nogroup.user`` the only member of a group that is admin of project A only."""
    admin = await world.actor("acl.admin")
    group_id = await world.admin.create_group(admin, name="Project-A-Admins")
    await world.admin.add_member(
        admin, group_id=group_id, user_id=world.store.user_id("nogroup.user")
    )
    await world.admin.grant(
        admin,
        group_id=group_id,
        target=ResourceRef(TENANT, canary_project_id(PROJECT_A)),
        role=GrantRole.ADMIN,
    )
    return await world.actor("nogroup.user")


Listing = Callable[[AdminWorld, CallerAccess], Awaitable[AdminPage[object]]]

LISTINGS: dict[str, Listing] = {
    "list_users": lambda w, a: w.admin.list_users(a, limit=10, cursor=None),
    "list_groups": lambda w, a: w.admin.list_groups(a, limit=10, cursor=None),
    "list_members": lambda w, a: w.admin.list_members(
        a, group_id=w.store.group_id("HR"), limit=10, cursor=None
    ),
    "list_grants": lambda w, a: w.admin.list_grants(a, group_id=None, limit=10, cursor=None),
    "list_keys": lambda w, a: w.admin.list_keys(a, limit=10, cursor=None),
}
"""Each admin listing, called with valid arguments on the canary corpus."""


async def loaded_access(store: InMemoryAccessStore, name: str) -> CallerAccess:
    """Return a corpus key's context straight from the store, without an access service."""
    loaded = await store.load_key(store.key_id(name))
    assert loaded is not None
    return CallerAccess(
        caller=loaded.caller,
        key_id=loaded.key_id,
        group_ids=loaded.group_ids,
        grants=loaded.grants,
        key_expires_at=loaded.expires_at,
    )


def assert_identical_not_found(error: BaseException) -> None:
    """Assert the one 404 of the admin service, with no store error chained to it."""
    assert type(error) is HarborNotFoundError
    assert str(error) == "not found"
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__ is True
