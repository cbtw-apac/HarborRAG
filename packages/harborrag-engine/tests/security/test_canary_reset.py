"""The canary reset: its guard, its reconcile as the admin, outputs and failures."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import pytest
from pydantic import SecretStr

from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborAuthError,
    HarborUnavailableError,
)
from harborrag_core.ports.canary import SinkSource
from harborrag_core.schemas.ids import ApiKeyId, GroupId, ProjectId, SourceId, TenantId, UserId
from harborrag_core.security.access_admin import (
    MAX_ADMIN_PAGE_LIMIT,
    AccessChange,
    AuditAction,
    AuditActor,
    IssuedKey,
    KeyIssue,
    TenantBootstrap,
)
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    TENANT_A,
    TENANT_B,
    CanaryAdmin,
    CanaryCorpus,
    CanaryDocument,
    CanaryProject,
    CanarySource,
    CanaryTenant,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import (
    Caller,
    CallerAccess,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
)
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.canary_sinks import InMemoryCanarySink
from harborrag_engine.security import (
    CANARY_ADMIN_KEY_NAME,
    DEFAULT_ADMIN_GROUP,
    BootstrapRequest,
    CanaryResetResult,
    CanaryResetTools,
    CanarySnapshot,
    reset_canary_corpus,
)

from .admin_world import AdminWorld, StoreState, build_world, store_state

pytestmark = [pytest.mark.unit, pytest.mark.acl]

OPERATOR = "ops.engineer"
SYSTEM_ACTOR = f"system:bootstrap:{OPERATOR}"
TENANT_A_ID = TenantId(TENANT_A)
TENANT_B_ID = TenantId(TENANT_B)
DOCUMENT_NAMES = ("canary.md", "note-1.md", "note-2.md")
ADMINS = {
    TENANT_A_ID: ("ACL-Admins", "acl.admin@example.com"),
    TENANT_B_ID: ("B-Admins", "tenantb.admin@example.com"),
}
"""Each tenant's admin group and admin email, as the corpus defines them."""
PAGE = 100
PINNED_DIGEST = "435d584efa3235600326ed025e029f7103f317f11cc5647328ff273b2e5a5cd9"
"""SHA-256 of the canonical JSON of the snapshot in the digest test, computed by hand."""


class _FailsAfterBootstrap(InMemoryAccessStore):
    """A store that becomes unavailable once the first tenant bootstrap is applied."""

    async def apply(self, change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        """Apply the change, then fail every later call if it was a bootstrap."""
        applied = await super().apply(change, actor=actor, at=at)
        if isinstance(change, TenantBootstrap):
            self.fail = True
        return applied


class _FailsAfterKeyIssue(InMemoryAccessStore):
    """A store that becomes unavailable once a key is issued outside a bootstrap."""

    async def apply(self, change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        """Apply the change, then fail every later call if it issued a key."""
        applied = await super().apply(change, actor=actor, at=at)
        if isinstance(change, KeyIssue):
            self.fail = True
        return applied


class _UnguardedSink:
    """A canary sink with no tenant guard that only records which methods were called.

    Attributes:
        calls: Name of each port method called, in order.
    """

    calls: list[str]

    def __init__(self) -> None:
        self.calls = []

    async def sources(self, tenant_id: TenantId) -> tuple[SinkSource, ...]:
        """Record the call. The tenant holds no source."""
        self.calls.append("sources")
        return ()

    async def ensure_project(self, project: CanaryProject) -> ProjectId:
        """Record the call and return an ID made from the project key."""
        self.calls.append("ensure_project")
        return ProjectId(f"prj_unguarded_{project.key}")

    async def ensure_source(self, source: CanarySource, *, tenant_id: TenantId) -> SinkSource:
        """Record the call and return the source under IDs made from its keys."""
        self.calls.append("ensure_source")
        return SinkSource(
            source.key,
            ProjectId(f"prj_unguarded_{source.project_key}"),
            SourceId(f"src_unguarded_{source.key}"),
        )

    async def remove_source(self, source: SinkSource, *, tenant_id: TenantId) -> None:
        """Record the call."""
        self.calls.append("remove_source")

    async def ingest(
        self, source: SinkSource, documents: Sequence[CanaryDocument], *, tenant_id: TenantId
    ) -> None:
        """Record the call."""
        self.calls.append("ingest")


@dataclass(frozen=True)
class _ResetWorld:
    """An empty store behind both services and the sink the reset writes to."""

    world: AdminWorld
    sink: InMemoryCanarySink

    @property
    def store(self) -> InMemoryAccessStore:
        """The store behind both services."""
        return self.world.store

    @property
    def tools(self) -> CanaryResetTools:
        """What the reset acts through."""
        return CanaryResetTools(admin=self.world.admin, access=self.world.access, sink=self.sink)

    async def reset(
        self,
        *,
        environment: str = "dev",
        corpus: CanaryCorpus = CANARY_CORPUS,
        tenants: Collection[str] | None = None,
    ) -> CanaryResetResult:
        """Reset as the test operator, in dev unless told otherwise."""
        return await reset_canary_corpus(
            self.tools, environment=environment, operator=OPERATOR, corpus=corpus, tenants=tenants
        )

    async def actor(self, raw_key: SecretStr) -> CallerAccess:
        """Resolve a raw key through the access service."""
        return await self.world.access.context_for_key(raw_key.get_secret_value())

    async def group_names(self, tenant_id: TenantId) -> dict[GroupId, str]:
        """Return the name of each group of the tenant."""
        page = await self.store.list_groups(tenant_id, limit=PAGE, after=None)
        return {group.group_id: group.name for group in page.items}

    async def grants(self, tenant_id: TenantId) -> tuple[Grant, ...]:
        """Return every grant of the tenant."""
        page = await self.store.list_grants(tenant_id, group_id=None, limit=PAGE, after=None)
        return page.items

    async def user_id(self, tenant_id: TenantId, email: str) -> UserId:
        """Return the ID of the tenant's user with this email."""
        user = await self.store.find_user_by_email(tenant_id, email)
        assert user is not None
        return user.user_id


def _reset_world(store: InMemoryAccessStore | None = None) -> _ResetWorld:
    store = InMemoryAccessStore() if store is None else store
    return _ResetWorld(build_world(store), InMemoryCanarySink(store))


@dataclass(frozen=True)
class _Untouched:
    """What a refused reset must leave as it was."""

    state: StoreState
    calls: Counter[str]


def _untouched(world: _ResetWorld) -> _Untouched:
    return _Untouched(store_state(world.store), Counter(world.store.calls))


def _assert_untouched(world: _ResetWorld, before: _Untouched) -> None:
    assert store_state(world.store) == before.state
    assert world.store.calls == before.calls


async def _acting(world: _ResetWorld, result: CanaryResetResult) -> dict[TenantId, AuditActor]:
    """Return each tenant's acting admin principal and key, as audit rows name them."""
    acting: dict[TenantId, AuditActor] = {}
    for tenant_id, raw in result.admin_keys.items():
        access = await world.actor(raw)
        acting[tenant_id] = AuditActor(access.caller.principal_id, access.key_id)
    return acting


async def _sink_source(world: _ResetWorld, tenant_id: TenantId, key: str) -> ResourceRef:
    found = next(s for s in await world.sink.sources(tenant_id) if s.source_key == key)
    return ResourceRef(tenant_id, found.project_id, found.source_id)


async def _group_id(world: _ResetWorld, tenant_id: TenantId, name: str) -> GroupId:
    names = await world.group_names(tenant_id)
    return next(group_id for group_id, group in names.items() if group == name)


async def _deliver_nowhere(issued: IssuedKey) -> None:
    """Accept a bootstrap key and keep it nowhere."""


async def _live_key_ids(world: _ResetWorld, tenant_id: TenantId) -> set[str]:
    """Return the IDs of the tenant's unrevoked keys, on one page holding every key."""
    page = await world.store.list_keys(tenant_id, limit=10 * MAX_ADMIN_PAGE_LIMIT, after=None)
    return {key.key_id for key in page.items if key.revoked_at is None}


def _definition_snapshot(corpus: CanaryCorpus) -> CanarySnapshot:
    """Build the snapshot a fresh reset must give, from the corpus's own fields.

    It adds what the reset adds on top of the corpus: each admin's group, membership,
    tenant admin grant and ``canary-admin`` key.
    """
    project_of = {source.key: source.project_key for source in corpus.sources}
    people = [key for key in corpus.keys if key.kind is CallerKind.USER and key.email]
    return CanarySnapshot(
        users=frozenset({str(key.email) for key in people} | {a.email for a in corpus.admins}),
        groups=frozenset(
            {(group.tenant_id, group.name) for group in corpus.groups}
            | {(admin.tenant_id, admin.group_name) for admin in corpus.admins}
        ),
        memberships=frozenset(
            {(key.tenant_id, group, str(key.email)) for key in people for group in key.group_names}
            | {(admin.tenant_id, admin.group_name, admin.email) for admin in corpus.admins}
        ),
        grants=frozenset(
            {
                (
                    grant.tenant_id,
                    grant.group_name,
                    project_of[grant.source_key] if grant.source_key else grant.project_key,
                    grant.source_key,
                    grant.role.value,
                )
                for grant in corpus.grants
            }
            | {(admin.tenant_id, admin.group_name, None, None, "admin") for admin in corpus.admins}
        ),
        active_keys=frozenset(
            {
                (
                    key.tenant_id,
                    f"user:{key.email}" if key.email else f"group:{key.group_names[0]}",
                    "canary-" + key.name.replace(".", "-"),
                )
                for key in corpus.keys
            }
            | {
                (admin.tenant_id, f"user:{admin.email}", CANARY_ADMIN_KEY_NAME)
                for admin in corpus.admins
            }
        ),
        sources=frozenset(
            (corpus.project(source.project_key).tenant_id, source.project_key, source.key)
            for source in corpus.sources
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["staging", "prod"])
async def test_reset_refuses_outside_dev_before_any_read(environment: str) -> None:
    """Mutant killed: the environment check placed after the first sink read."""
    world = _reset_world()
    before = _untouched(world)

    with pytest.raises(CanaryResetRefusedError) as refused:
        await world.reset(environment=environment)

    assert refused.value.reason is CanaryRefusal.NOT_DEV
    assert str(refused.value) == "canary reset refused: not_dev"
    assert world.sink.calls == []
    _assert_untouched(world, before)


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant", ["DEFAULT", "CANARY-NOPE"])
async def test_reset_refuses_a_tenant_that_is_not_a_test_tenant(tenant: str) -> None:
    """Mutant killed: a prefix-only check, which accepts ``CANARY-NOPE``.

    The corpus copy names an admin for the tenant but not the tenant, so a reset that
    accepted it would go on to write.
    """
    corpus = replace(
        CANARY_CORPUS,
        admins=(
            *CANARY_CORPUS.admins,
            CanaryAdmin(tenant, "nope.admin", "nope.admin@example.com", "Nope-Admins"),
        ),
    )
    world = _reset_world()
    before = _untouched(world)

    with pytest.raises(CanaryResetRefusedError) as refused:
        await world.reset(corpus=corpus, tenants=[TENANT_A, tenant])

    assert refused.value.reason is CanaryRefusal.NOT_A_TEST_TENANT
    assert refused.value.tenant_id == tenant
    assert str(refused.value) == f"canary reset refused: not_a_test_tenant, tenant {tenant}"
    assert world.sink.calls == []
    _assert_untouched(world, before)


@pytest.mark.asyncio
async def test_reset_refuses_a_corpus_tenant_without_the_prefix() -> None:
    """Mutant killed: a corpus-membership-only check, which accepts tenant ``acme``.

    ``acme`` has its own admin, so a reset that accepted it would go on to write. The sink
    here has no tenant guard, so only the reset's own guard can refuse.
    """
    corpus = replace(
        CANARY_CORPUS,
        tenants=(*CANARY_CORPUS.tenants, CanaryTenant("acme")),
        admins=(
            *CANARY_CORPUS.admins,
            CanaryAdmin("acme", "acme.admin", "acme.admin@example.com", "Acme-Admins"),
        ),
    )
    world = _reset_world()
    sink = _UnguardedSink()
    tools = CanaryResetTools(admin=world.world.admin, access=world.world.access, sink=sink)
    before = _untouched(world)

    with pytest.raises(CanaryResetRefusedError) as refused:
        await reset_canary_corpus(
            tools, environment="dev", operator=OPERATOR, corpus=corpus, tenants=["acme"]
        )

    assert refused.value.reason is CanaryRefusal.NOT_A_TEST_TENANT
    assert refused.value.tenant_id == "acme"
    assert sink.calls == []
    _assert_untouched(world, before)


@pytest.mark.asyncio
async def test_foreign_source_in_any_tenant_refuses_the_whole_reset_before_any_write() -> None:
    """Mutant killed: a per-tenant guard interleaved with writes, writing TENANT_A first."""
    world = _reset_world()
    world.sink.add_foreign_source(TENANT_B, "intruder")
    before = _untouched(world)

    with pytest.raises(CanaryResetRefusedError) as refused:
        await world.reset()

    assert refused.value.reason is CanaryRefusal.FOREIGN_SOURCE
    assert (refused.value.tenant_id, refused.value.source_key) == (TENANT_B, "intruder")
    assert str(refused.value) == (
        f"canary reset refused: foreign_source, tenant {TENANT_B}, source intruder"
    )
    assert set(world.sink.calls) == {"sources"}
    _assert_untouched(world, before)


@pytest.mark.asyncio
async def test_first_reset_bootstraps_each_tenant_admin_from_the_definition() -> None:
    """Mutant killed: the default bootstrap group, so ``acl.admin`` sits in two groups."""
    world = _reset_world()

    result = await world.reset()

    bootstraps = [row for row in world.store.audit if row.action is AuditAction.TENANT_BOOTSTRAPPED]
    assert sorted(row.tenant_id for row in bootstraps) == [TENANT_A_ID, TENANT_B_ID]
    assert {row.actor for row in bootstraps} == {SYSTEM_ACTOR}
    for tenant_id, (admin_group, email) in ADMINS.items():
        admin = await world.actor(result.admin_keys[tenant_id])
        names = await world.group_names(tenant_id)
        assert admin.caller.id == await world.user_id(tenant_id, email)
        assert {names[group_id] for group_id in admin.group_ids} == {admin_group}


@pytest.mark.asyncio
async def test_second_reset_resumes_with_a_system_issued_admin_key() -> None:
    """Mutant killed: re-bootstrapping, which raises the 409 and fails the reset."""
    world = _reset_world()
    await world.reset()
    first_run = len(world.store.audit)

    second = await world.reset()

    rows = world.store.audit[first_run:]
    assert AuditAction.TENANT_BOOTSTRAPPED not in {row.action for row in rows}
    system_rows = [row for row in rows if row.actor.startswith("system:")]
    assert sorted((row.tenant_id, row.action) for row in system_rows) == [
        (TENANT_A_ID, AuditAction.KEY_ISSUED),
        (TENANT_B_ID, AuditAction.KEY_ISSUED),
    ]
    for row in system_rows:
        admin = await world.actor(second.admin_keys[row.tenant_id])
        assert row.actor == SYSTEM_ACTOR
        assert row.actor_key_id is None
        assert row.target_id == admin.key_id
        assert admin.caller.id == await world.user_id(row.tenant_id, ADMINS[row.tenant_id][1])
        assert row.details["owner"] == admin.caller.principal_id
        issued = await world.store.find_key(row.tenant_id, ApiKeyId(row.target_id))
        assert issued is not None
        assert issued.name == CANARY_ADMIN_KEY_NAME


@pytest.mark.asyncio
async def test_reset_twice_gives_the_same_snapshot() -> None:
    """Mutants killed: old keys not revoked; a snapshot holding IDs or timestamps."""
    world = _reset_world()
    first = await world.reset()
    world.world.clock.advance(3600)

    second = await world.reset()

    assert first.snapshot == second.snapshot
    assert first.snapshot.digest() == second.snapshot.digest()
    for raw in (*first.keys.values(), *first.admin_keys.values()):
        with pytest.raises(HarborAuthError):
            await world.actor(raw)
    for name, raw in second.keys.items():
        key = CANARY_CORPUS.key(name)
        access = await world.actor(raw)
        names = await world.group_names(TenantId(key.tenant_id))
        assert access.caller.kind is key.kind
        assert {names[group_id] for group_id in access.group_ids} == set(key.group_names)


@pytest.mark.asyncio
async def test_reset_restores_revoked_grants_and_removed_members() -> None:
    """Mutant killed: members and grants created on the first run only."""
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    hr = await _group_id(world, TENANT_A_ID, "HR")
    recruiting = await _sink_source(world, TENANT_A_ID, "recruiting")
    hr_recruiting = next(
        g for g in await world.grants(TENANT_A_ID) if g.group_id == hr and g.target == recruiting
    )
    await world.world.admin.revoke_grant(admin, grant_id=hr_recruiting.grant_id)
    await world.world.admin.remove_member(
        admin,
        group_id=await _group_id(world, TENANT_A_ID, "Recruitment"),
        user_id=await world.user_id(TENANT_A_ID, "hr.user@example.com"),
    )

    second = await world.reset()

    assert second.snapshot == first.snapshot


@pytest.mark.asyncio
async def test_reset_removes_members_the_definition_does_not_name() -> None:
    """Mutant killed: unnamed members kept, such as ``nogroup.user`` added to HR."""
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    await world.world.admin.add_member(
        admin,
        group_id=await _group_id(world, TENANT_A_ID, "HR"),
        user_id=await world.user_id(TENANT_A_ID, "nogroup.user@example.com"),
    )

    second = await world.reset()

    assert second.snapshot == first.snapshot


@pytest.mark.asyncio
async def test_reset_revokes_keys_past_the_first_listing_page() -> None:
    """Mutant killed: listings read to their first page only, which leaves keys live.

    Revoked keys stay listed, so a tenant's key list passes one page after a few resets.
    Whatever IDs the keys get, at least 6 keys the reset must revoke sit past the first
    page. The live keys are counted in the store itself, on one page holding every key.
    """
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    owner = Caller(
        CallerKind.USER, await world.user_id(TENANT_A_ID, "nogroup.user@example.com"), TENANT_A_ID
    )
    for number in range(MAX_ADMIN_PAGE_LIMIT):
        await world.world.admin.issue_key(
            admin, owner=owner, name=f"extra-{number}", lifetime=timedelta(hours=1)
        )

    second = await world.reset()

    every_key = await world.store.list_keys(
        TENANT_A_ID, limit=10 * MAX_ADMIN_PAGE_LIMIT, after=None
    )
    live = [key.name for key in every_key.items if key.revoked_at is None]
    corpus_keys = {key for key in second.keys if CANARY_CORPUS.key(key).tenant_id == TENANT_A}
    assert len(live) == len(corpus_keys) + 1
    assert all(not name.startswith("extra-") for name in live)
    assert second.snapshot == first.snapshot


@pytest.mark.asyncio
async def test_reset_revokes_grants_the_definition_does_not_name_but_keeps_admin_grants() -> None:
    """Mutants killed: unnamed grants kept; admin grants revoked, breaking the resume."""
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    engineering = await _group_id(world, TENANT_A_ID, "Engineering")
    employees = await _sink_source(world, TENANT_A_ID, "employees")
    await world.world.admin.grant(
        admin, group_id=engineering, target=employees, role=GrantRole.READER
    )

    second = await world.reset()

    assert second.snapshot == first.snapshot
    assert not [
        g
        for g in await world.grants(TENANT_A_ID)
        if g.group_id == engineering and g.target == employees
    ]
    for tenant_id, (admin_group, _) in ADMINS.items():
        group_id = await _group_id(world, tenant_id, admin_group)
        tenant_admin = (group_id, ResourceRef(tenant_id), GrantRole.ADMIN)
        assert tenant_admin in {
            (g.group_id, g.target, g.role) for g in await world.grants(tenant_id)
        }
    await world.reset()


@pytest.mark.asyncio
async def test_reset_replaces_a_named_grant_given_another_role() -> None:
    """Mutant killed: grants matched on group and target only, keeping the wrong role."""
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    hr = await _group_id(world, TENANT_A_ID, "HR")
    employees = await _sink_source(world, TENANT_A_ID, "employees")
    hr_employees = next(
        g for g in await world.grants(TENANT_A_ID) if g.group_id == hr and g.target == employees
    )
    await world.world.admin.revoke_grant(admin, grant_id=hr_employees.grant_id)
    await world.world.admin.grant(admin, group_id=hr, target=employees, role=GrantRole.INGESTOR)

    second = await world.reset()

    assert second.snapshot == first.snapshot


@pytest.mark.asyncio
async def test_known_extra_source_is_removed_not_refused() -> None:
    """Mutants killed: the extra source refused, or removed before its grants.

    Refused means taken for a foreign source. The sink refuses to remove a source that a
    grant still names.
    """
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    extra = await world.sink.ensure_source(CANARY_CORPUS.extra_sources[0], tenant_id=TENANT_A_ID)
    await world.world.admin.grant(
        admin,
        group_id=await _group_id(world, TENANT_A_ID, "Engineering"),
        target=ResourceRef(TENANT_A_ID, extra.project_id, extra.source_id),
        role=GrantRole.READER,
    )

    second = await world.reset()

    assert "extra" not in {source.source_key for source in await world.sink.sources(TENANT_A_ID)}
    assert world.sink.calls.count("remove_source") == 1
    assert "extra" not in second.source_ids
    assert second.snapshot == first.snapshot


@pytest.mark.asyncio
async def test_reset_writes_through_the_admin_service_as_the_admin() -> None:
    """Mutant killed: the reconcile writing through the store with the system actor.

    That bypasses the admin rules. Only the bootstrap and the resume key are system rows.
    """
    world = _reset_world()
    for _ in range(2):
        start = len(world.store.audit)
        result = await world.reset()
        acting = await _acting(world, result)
        rows = world.store.audit[start:]
        system_rows = [row for row in rows if row.actor.startswith("system:")]
        assert sorted(row.tenant_id for row in system_rows) == [TENANT_A_ID, TENANT_B_ID]
        assert {row.actor for row in system_rows} == {SYSTEM_ACTOR}
        for row in rows:
            if row in system_rows:
                continue
            assert AuditActor(row.actor, row.actor_key_id) == acting[row.tenant_id]


@pytest.mark.asyncio
async def test_reset_reports_one_hidden_key_per_corpus_key() -> None:
    """Mutant killed: ``str`` for ``SecretStr``, which shows raw keys in ``repr``."""
    world = _reset_world()

    result = await world.reset()

    assert set(result.keys) == {key.name for key in CANARY_CORPUS.keys}
    assert set(result.admin_keys) == {TENANT_A_ID, TENANT_B_ID}
    assert all(
        isinstance(raw, SecretStr) for raw in (*result.keys.values(), *result.admin_keys.values())
    )
    assert "hrk_" not in repr(result)


@pytest.mark.asyncio
async def test_reset_ingests_every_corpus_source_once_with_its_documents() -> None:
    """Mutant killed: the extra source ingested too, or a source ingested twice."""
    world = _reset_world()

    await world.reset()

    assert world.sink.ingested == {source.key: DOCUMENT_NAMES for source in CANARY_CORPUS.sources}
    assert world.sink.calls.count("ingest") == len(CANARY_CORPUS.sources)


@pytest.mark.asyncio
async def test_reset_returns_the_sinks_ids() -> None:
    """Mutant killed: IDs derived with ``canary_project_id`` and ``canary_source_id``."""
    world = _reset_world()

    result = await world.reset()

    held = [s for tenant in (TENANT_A_ID, TENANT_B_ID) for s in await world.sink.sources(tenant)]
    assert result.source_ids == {s.source_key: s.source_id for s in held}
    assert result.project_ids == {
        project.key: next(s.project_id for s in held if s.source_key == source.key)
        for project in CANARY_CORPUS.projects
        for source in CANARY_CORPUS.sources
        if source.project_key == project.key
    }
    assert result.source_ids["employees"] != canary_source_id("employees")
    assert result.project_ids[PROJECT_A] != canary_project_id(PROJECT_A)


@pytest.mark.asyncio
async def test_snapshot_names_the_definition_without_ids() -> None:
    """A fresh reset holds exactly the corpus's users, groups, members, grants, keys.

    Mutants killed: sink IDs in the snapshot instead of project and source keys; an
    over-grant in the reset's definition (HR reader on ``tech``); a dropped grant
    (Recruitment's on ``recruiting``).
    """
    world = _reset_world()

    snapshot = (await world.reset()).snapshot

    assert snapshot == _definition_snapshot(CANARY_CORPUS)
    assert ("CANARY-TENANT-A", "HR", PROJECT_A, "employees", "reader") in snapshot.grants
    assert (
        "CANARY-TENANT-A",
        "Engineering",
        "canary-internal-eng",
        None,
        "reader",
    ) in snapshot.grants
    assert ("CANARY-TENANT-B", "B-Admins", None, None, "admin") in snapshot.grants
    assert ("CANARY-TENANT-A", "Recruitment", "hr.user@example.com") in snapshot.memberships
    assert ("CANARY-TENANT-B", "B-Admins") in snapshot.groups
    assert "tenantb.admin@example.com" in snapshot.users
    assert snapshot.sources == {
        (CANARY_CORPUS.project(s.project_key).tenant_id, s.project_key, s.key)
        for s in CANARY_CORPUS.sources
    }
    assert snapshot.active_keys == {
        ("CANARY-TENANT-A", "user:acl.admin@example.com", CANARY_ADMIN_KEY_NAME),
        ("CANARY-TENANT-B", "user:tenantb.admin@example.com", CANARY_ADMIN_KEY_NAME),
        ("CANARY-TENANT-A", "user:hr.user@example.com", "canary-hr-user"),
        ("CANARY-TENANT-A", "user:eng.user@example.com", "canary-eng-user"),
        ("CANARY-TENANT-B", "user:tenantb.user@example.com", "canary-tenantb-user"),
        ("CANARY-TENANT-A", "user:acl.admin@example.com", "canary-acl-admin"),
        ("CANARY-TENANT-A", "user:nogroup.user@example.com", "canary-nogroup-user"),
        ("CANARY-TENANT-A", "group:Workflow-Service", "canary-workflow-service"),
    }


@pytest.mark.asyncio
async def test_reset_recovers_a_tenant_first_bootstrapped_with_the_default_group() -> None:
    """Mutant killed: members removed before the admin's group and grant are restored.

    The bootstrap CLI's default group is ``tenant-admins``. Removing the admin from it
    first would leave the tenant without an admin, on every run. The emptied group stays.
    """
    world = _reset_world()
    await world.world.admin.bootstrap_admin(
        BootstrapRequest(
            tenant_id=TENANT_A_ID,
            email="acl.admin@example.com",
            display_name="ACL Admin",
            operator=OPERATOR,
            key_name="first-admin",
            lifetime=timedelta(days=7),
        ),
        deliver=_deliver_nowhere,
    )

    first = await world.reset()
    second = await world.reset()

    definition = _definition_snapshot(CANARY_CORPUS)
    assert replace(first.snapshot, groups=definition.groups) == definition
    assert first.snapshot.groups == definition.groups | {(TENANT_A, DEFAULT_ADMIN_GROUP)}
    assert second.snapshot == first.snapshot
    admin = await world.actor(second.admin_keys[TENANT_A_ID])
    names = await world.group_names(TENANT_A_ID)
    assert {names[group_id] for group_id in admin.group_ids} == {"ACL-Admins"}


@pytest.mark.asyncio
async def test_reset_recovers_when_admin_rights_moved_to_another_group() -> None:
    """Mutant killed: members removed before the admin's group and grant are restored.

    Engineering holds the tenant admin grant and ``acl.admin``, and ``ACL-Admins`` lost its
    grant. Removing ``acl.admin`` from Engineering first strips the acting admin.
    """
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    engineering = await _group_id(world, TENANT_A_ID, "Engineering")
    acl_admins = await _group_id(world, TENANT_A_ID, "ACL-Admins")
    acl_admin = await world.user_id(TENANT_A_ID, "acl.admin@example.com")
    await world.world.admin.add_member(admin, group_id=engineering, user_id=acl_admin)
    await world.world.admin.grant(
        admin, group_id=engineering, target=ResourceRef(TENANT_A_ID), role=GrantRole.ADMIN
    )
    for grant in await world.grants(TENANT_A_ID):
        if grant.group_id == acl_admins:
            await world.world.admin.revoke_grant(admin, grant_id=grant.grant_id)

    second = await world.reset()
    third = await world.reset()

    assert second.snapshot == first.snapshot
    assert third.snapshot == first.snapshot


@pytest.mark.asyncio
async def test_reset_restores_the_admin_grant_before_replacing_a_wrong_role() -> None:
    """Mutant killed: the admin group's grant restored after the other named grants.

    In TENANT-B, ``tenantb.admin`` is admin only through B-Staff, whose tenant grant became
    admin. Replacing that grant with the named reader one first would remove the last admin.
    """
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_B_ID])
    staff = await _group_id(world, TENANT_B_ID, "B-Staff")
    b_admins = await _group_id(world, TENANT_B_ID, "B-Admins")
    tenant = ResourceRef(TENANT_B_ID)
    for grant in await world.grants(TENANT_B_ID):
        if grant.group_id == staff:
            await world.world.admin.revoke_grant(admin, grant_id=grant.grant_id)
    await world.world.admin.grant(admin, group_id=staff, target=tenant, role=GrantRole.ADMIN)
    await world.world.admin.add_member(
        admin, group_id=staff, user_id=await world.user_id(TENANT_B_ID, "tenantb.admin@example.com")
    )
    for grant in await world.grants(TENANT_B_ID):
        if grant.group_id == b_admins:
            await world.world.admin.revoke_grant(admin, grant_id=grant.grant_id)

    second = await world.reset()

    assert second.snapshot == first.snapshot


@pytest.mark.asyncio
async def test_failed_run_revokes_the_keys_it_issued() -> None:
    """Mutant killed: a failed run keeping its keys live, with their raw values lost.

    The next reset then recovers the tenant.
    """
    world = _reset_world()
    first = await world.reset()
    start = len(world.store.audit)
    world.sink.fail_ingest = "tech"

    with pytest.raises(HarborUnavailableError, match="tech"):
        await world.reset()

    issued = {
        row.target_id
        for row in world.store.audit[start:]
        if row.action is AuditAction.KEY_ISSUED and row.tenant_id == TENANT_A_ID
    }
    assert len(issued) == 1 + len([k for k in CANARY_CORPUS.keys if k.tenant_id == TENANT_A])
    assert not issued & await _live_key_ids(world, TENANT_A_ID)
    world.sink.fail_ingest = None
    assert (await world.reset()).snapshot == first.snapshot


@pytest.mark.asyncio
async def test_failed_later_tenant_revokes_the_earlier_tenants_run_keys() -> None:
    """Mutant killed: only the failing tenant's keys revoked; TENANT_A's keys stay live.

    TENANT_A is reset in full before TENANT-B's ingest fails, and no result carries its keys.
    """
    world = _reset_world()
    first = await world.reset()
    start = len(world.store.audit)
    world.sink.fail_ingest = "tenantb"

    with pytest.raises(HarborUnavailableError, match="tenantb"):
        await world.reset()

    issued = {
        row.target_id for row in world.store.audit[start:] if row.action is AuditAction.KEY_ISSUED
    }
    live = await _live_key_ids(world, TENANT_A_ID) | await _live_key_ids(world, TENANT_B_ID)
    assert len(issued) == len(CANARY_CORPUS.keys) + len(CANARY_CORPUS.admins)
    assert not issued & live
    world.sink.fail_ingest = None
    assert (await world.reset()).snapshot == first.snapshot


@pytest.mark.asyncio
async def test_keys_a_failed_run_cannot_revoke_are_noted_on_the_original_error() -> None:
    """Mutant killed: a failed revocation raised instead of the run's own error.

    The store goes down once the first corpus key is issued, so the run fails and its two
    keys, the admin's and that corpus key, cannot be revoked.
    """
    world = _reset_world(_FailsAfterKeyIssue())

    with pytest.raises(HarborUnavailableError) as failed:
        await world.reset()

    assert failed.value.__notes__ == [
        "2 keys this canary reset issued could not be revoked; the next reset revokes them"
    ]


@pytest.mark.asyncio
async def test_reset_refuses_clearly_when_the_corpus_admin_cannot_act() -> None:
    """Mutants killed: reissue's not-found passed on bare; the admin fetched late.

    Late means after the sink writes. ``acl.admin`` left ``ACL-Admins`` while ``hr.user``
    stayed admin there. The refusal names the tenant, the reason and the fix, and nothing
    is written to the tenant.
    """
    world = _reset_world()
    first = await world.reset()
    admin = await world.actor(first.admin_keys[TENANT_A_ID])
    acl_admins = await _group_id(world, TENANT_A_ID, "ACL-Admins")
    await world.world.admin.add_member(
        admin, group_id=acl_admins, user_id=await world.user_id(TENANT_A_ID, "hr.user@example.com")
    )
    await world.world.admin.remove_member(
        admin,
        group_id=acl_admins,
        user_id=await world.user_id(TENANT_A_ID, "acl.admin@example.com"),
    )
    world.sink.calls.clear()
    before = store_state(world.store)

    with pytest.raises(CanaryResetRefusedError) as refused:
        await world.reset()

    assert refused.value.reason is CanaryRefusal.NO_ACTING_ADMIN
    assert refused.value.tenant_id == TENANT_A
    assert str(refused.value) == (
        f"canary reset refused: no_acting_admin, tenant {TENANT_A}: the corpus admin needs an"
        " admin grant on the whole tenant; as a current admin of the tenant, create the corpus"
        " admin user if it is missing and add it to a group that holds that grant, then reset"
        " again"
    )
    assert world.sink.calls == ["sources", "sources"]
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_reset_of_one_tenant_leaves_the_other_untouched() -> None:
    """Mutant killed: every corpus tenant reset when only one was named."""
    world = _reset_world()
    await world.reset()
    tenant_b_rows = [row for row in world.store.audit if row.tenant_id == TENANT_B_ID]
    tenant_b_keys = await _live_key_ids(world, TENANT_B_ID)
    tenant_b_sources = await world.sink.sources(TENANT_B_ID)

    result = await world.reset(tenants=[TENANT_A])

    assert set(result.admin_keys) == {TENANT_A_ID}
    assert set(result.keys) == {k.name for k in CANARY_CORPUS.keys if k.tenant_id == TENANT_A}
    assert [row for row in world.store.audit if row.tenant_id == TENANT_B_ID] == tenant_b_rows
    assert await _live_key_ids(world, TENANT_B_ID) == tenant_b_keys
    assert await world.sink.sources(TENANT_B_ID) == tenant_b_sources


def test_snapshot_digest_is_pinned_and_takes_grants_without_a_project() -> None:
    """Mutants killed: a changed canonical form; sorting ``None`` beside text."""
    snapshot = CanarySnapshot(
        users=frozenset({"b@example.com", "a@example.com"}),
        groups=frozenset({("T", "G")}),
        memberships=frozenset({("T", "G", "a@example.com")}),
        grants=frozenset({("T", "G", None, None, "admin"), ("T", "G", "p", "s", "reader")}),
        active_keys=frozenset({("T", "user:a@example.com", "k")}),
        sources=frozenset({("T", "p", "s")}),
    )

    assert snapshot.digest() == PINNED_DIGEST


@pytest.mark.asyncio
async def test_store_outage_mid_reset_raises_and_returns_no_keys() -> None:
    """Mutant killed: a store failure swallowed per change, which returns keys anyway."""
    world = _reset_world(_FailsAfterBootstrap())

    with pytest.raises(HarborUnavailableError):
        await world.reset()

    assert "ingest" not in world.sink.calls


@pytest.mark.asyncio
async def test_failed_ingest_raises_naming_the_source() -> None:
    """Mutant killed: an ingest failure caught and skipped, which returns keys anyway."""
    world = _reset_world()
    world.sink.fail_ingest = "tech"

    with pytest.raises(HarborUnavailableError, match="tech"):
        await world.reset()


@pytest.mark.asyncio
async def test_reset_logs_counts_per_tenant_without_keys_or_emails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mutant killed: a raw key or an admin's email in the per-tenant log record."""
    caplog.set_level(logging.INFO, logger="harborrag.engine.security.canary_reset")
    world = _reset_world()

    await world.reset()

    done = [r for r in caplog.records if r.getMessage() == "canary_reset.tenant_done"]
    assert [record.__dict__["tenant_id"] for record in done] == [TENANT_A, TENANT_B]
    logged = repr([record.__dict__ for record in done])
    assert "hrk_" not in logged
    assert "@example.com" not in logged
    assert done[0].__dict__["keys_issued"] == 5


@pytest.mark.parametrize("key", ["extra", "employees"])
@pytest.mark.asyncio
async def test_project_mismatch_refuses_a_known_source_key(key: str) -> None:
    """A matching key alone cannot establish ownership when sink IDs differ."""
    world = _reset_world()
    world.sink.add_foreign_source(TENANT_A, key)
    before = _untouched(world)
    with pytest.raises(CanaryResetRefusedError) as refused:
        await world.reset()
    assert refused.value.reason is CanaryRefusal.FOREIGN_SOURCE
    _assert_untouched(world, before)
