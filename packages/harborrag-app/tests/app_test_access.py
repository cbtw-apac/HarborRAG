"""API keys over the in-memory access store, for the app tests.

Every fixture builds its own store and keys, so a revoked key or a failing store never
reaches another test. People are synthetic and use ``example.com``.

Typical usage example:

    access = access_fixture()
    response = client.get("/v1/me", headers=access.headers("hr.user"))
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

import pytest

from harborrag_app.operations.contract import OPERATIONS, RouteClass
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
from harborrag_engine.security.access_service import AccessService, AccessServiceOptions

KEY_ENVIRONMENT = "dev"
"""Environment of every key; the app tests run with ``HARBORRAG_ENV=dev``."""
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
        keys: Raw key of each key name in the corpus.
        monotonic: Clock of the service's context cache.
    """

    store: InMemoryAccessStore
    service: AccessService
    keys: Mapping[str, str]
    monotonic: FakeMonotonic

    def headers(self, key_name: str, **extra: str) -> dict[str, str]:
        """Return the ``Authorization`` header of ``key_name``, plus any ``extra`` headers."""
        return {"Authorization": f"Bearer {self.keys[key_name]}", **extra}

    def principal_id(self, key_name: str) -> str:
        """Return ``user:<id>``, the principal of the user who owns the personal key ``key_name``."""
        return f"user:{self.store.user_id(key_name)}"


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


def access_fixture(corpus: CanaryCorpus = CANARY_CORPUS) -> AccessFixture:
    """Build a store from ``corpus`` and an access service over it with a fake clock."""
    store, keys = InMemoryAccessStore.from_corpus(corpus, environment=KEY_ENVIRONMENT)
    monotonic = FakeMonotonic()
    service = AccessService(
        store, AccessServiceOptions(environment=KEY_ENVIRONMENT), monotonic=monotonic
    )
    return AccessFixture(store, service, keys, monotonic)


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


@pytest.fixture
def open_chat_routes() -> Iterator[None]:
    """Serve the routes closed under ACL as protected ones, so chat behaviour stays tested.

    Each ``CLOSED`` entry of ``OPERATIONS`` keeps its action, target and rate bucket. The
    patch has its own ``MonkeyPatch``, so a test's ``monkeypatch.undo()`` leaves the routes
    open. The closure itself is tested in ``test_api_acl_key_check``. PR 9 opens these
    routes and deletes this fixture.
    """
    with pytest.MonkeyPatch.context() as patch:
        for name, spec in list(OPERATIONS.items()):
            if spec.access.route_class is RouteClass.CLOSED:
                opened = replace(
                    spec, access=replace(spec.access, route_class=RouteClass.PROTECTED)
                )
                patch.setitem(OPERATIONS, name, opened)  # type: ignore[arg-type]  # the registry is a dict behind a Mapping type
        yield
