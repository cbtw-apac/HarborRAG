"""``AccessAdminStore.apply`` re-checks the acting key inside the change's own transaction.

The admin service reads the actor's grants before it calls the store, so access taken away
in between must still stop the change. The contract runs on the in-memory store, SQLite and
PostgreSQL; the races between two open transactions run on PostgreSQL only.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import SqlApiKeyManager
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
)
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.ports.access import AccessAdminStore
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GroupId,
    TenantId,
    UserId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.access_admin import (
    AccessChange,
    AuditActor,
    GrantRevocation,
    GroupDeletion,
    KeyIssue,
    KeyRevocation,
    KeyRotation,
    MembershipRemoval,
    NewGrant,
    NewGroup,
    NewMembership,
    NewUser,
)
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_project_id,
)
from harborrag_core.security.context import AccessContext
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import KEY_LIFETIME

from .conftest import WORLD_BACKENDS, AdminWorld
from .sql_world import SqlCanaryWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

ON_EVERY_STORE = pytest.mark.parametrize("world_backend", WORLD_BACKENDS, indirect=True)
TENANT_A_ID = TenantId(TENANT_A)
AT = CANARY_ISSUED_AT + timedelta(days=1)
OPERATOR = AuditActor.system("test-operator")
ADMINS = "ACL-Admins"
HANG_GUARD_SECONDS = 15.0
"""Fails a race test whose second change would otherwise wait for the first one forever."""


def _actor(world: AdminWorld | SqlCanaryWorld, name: str = "acl.admin") -> AuditActor:
    return AuditActor(f"user:{world.user_id(name)}", world.key_id(name))


def _admin_grant(group_id: GroupId, target: ResourceRef) -> NewGrant:
    return NewGrant(Grant(new_grant_id(), group_id, target, GrantRole.ADMIN))


def _key_issue(owner: Caller) -> KeyIssue:
    key = generate_key("dev")
    expires_at = AT + timedelta(days=7)
    return KeyIssue(ApiKeyId(key.key_id), owner, "ci", "dev", expires_at, key.secret_hash)


def _new_group() -> NewGroup:
    return NewGroup(TENANT_A_ID, new_group_id(), "Support")


async def _add_second_admin(store: AccessAdminStore) -> None:
    """Give the tenant another admin, in its own group, so that ``acl.admin`` may be removed."""
    user = NewUser(TENANT_A_ID, new_user_id(), "second.admin@example.com", "Synthetic Person")
    group = NewGroup(TENANT_A_ID, new_group_id(), "Second-Admins")
    for change in (
        user,
        group,
        _admin_grant(group.group_id, ResourceRef(TENANT_A_ID)),
        NewMembership(TENANT_A_ID, group.group_id, user.user_id),
    ):
        await store.apply(change, actor=OPERATOR, at=AT)


async def _refused(world: AdminWorld, change: AccessChange, actor: AuditActor) -> HarborAuthError:
    """Apply ``change`` as ``actor``, expecting an auth refusal that writes nothing."""
    before = await world.row_counts()
    with pytest.raises(HarborAuthError) as refusal:
        await world.store.apply(change, actor=actor, at=AT)
    assert await world.row_counts() == before
    return refusal.value


async def _not_found(world: AdminWorld, change: AccessChange, actor: AuditActor) -> None:
    """Apply ``change`` as ``actor``, expecting the one 404 and nothing written."""
    before = await world.row_counts()
    with pytest.raises(HarborNotFoundError, match="^not found$"):
        await world.store.apply(change, actor=actor, at=AT)
    assert await world.row_counts() == before


@ON_EVERY_STORE
async def test_an_actor_removed_from_its_admin_group_cannot_put_itself_back(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant: ``apply`` trusting the grants the service read before the removal."""
    actor, admins = _actor(admin_world), admin_world.group_id(ADMINS)
    user_id = admin_world.user_id("acl.admin")
    removal = MembershipRemoval(TENANT_A_ID, admins, user_id)
    await _add_second_admin(admin_world.store)
    await admin_world.store.apply(removal, actor=OPERATOR, at=AT)

    refusal = await _refused(admin_world, NewMembership(TENANT_A_ID, admins, user_id), actor)

    assert refusal.forbidden


@ON_EVERY_STORE
async def test_an_actor_whose_grant_was_revoked_cannot_grant_it_again(
    admin_world: AdminWorld,
) -> None:
    """Kills the mutant: the re-check reading memberships only, not the groups' grants."""
    actor, admins = _actor(admin_world), admin_world.group_id(ADMINS)
    await _add_second_admin(admin_world.store)
    held = await admin_world.store.list_grants(TENANT_A_ID, group_id=admins, limit=100, after=None)
    for grant in held.items:
        revocation = GrantRevocation(TENANT_A_ID, grant.grant_id)
        await admin_world.store.apply(revocation, actor=OPERATOR, at=AT)

    refusal = await _refused(admin_world, _admin_grant(admins, ResourceRef(TENANT_A_ID)), actor)

    assert refusal.forbidden


@ON_EVERY_STORE
async def test_a_revoked_key_changes_nothing(admin_world: AdminWorld) -> None:
    """Kills the mutant: only the grants re-checked, so a revoked key still issues keys."""
    actor = _actor(admin_world)
    revocation = KeyRevocation(TENANT_A_ID, admin_world.key_id("acl.admin"), "laptop lost")
    await admin_world.store.apply(revocation, actor=OPERATOR, at=AT)

    refusal = await _refused(admin_world, _new_group(), actor)

    assert not refusal.forbidden


@ON_EVERY_STORE
async def test_an_expired_key_changes_nothing(admin_world: AdminWorld) -> None:
    """Kills the mutant: the key's expiry left out, or compared with ``>=``."""
    expiry = CANARY_ISSUED_AT + KEY_LIFETIME

    with pytest.raises(HarborAuthError) as refusal:
        await admin_world.store.apply(_new_group(), actor=_actor(admin_world), at=expiry)

    assert not refusal.value.forbidden


@ON_EVERY_STORE
async def test_a_key_that_is_not_the_actors_changes_nothing(admin_world: AdminWorld) -> None:
    """Kills the mutant: the key's owner never compared with the principal that is audited."""
    actor = AuditActor(f"user:{admin_world.user_id('hr.user')}", admin_world.key_id("acl.admin"))

    refusal = await _refused(admin_world, _new_group(), actor)

    assert not refusal.forbidden


@ON_EVERY_STORE
async def test_a_tenants_admin_changes_nothing_in_another_tenant(admin_world: AdminWorld) -> None:
    """Kills the mutant: the actor's grants compared without the tenant of the change."""
    change = NewGroup(TenantId(TENANT_B), new_group_id(), "Support")

    assert (await _refused(admin_world, change, _actor(admin_world))).forbidden


async def _give_all_tenants(world: AdminWorld, group_id: GroupId) -> None:
    """Give a group an admin grant on all tenants, as only an operator can."""
    target = ResourceRef(TENANT_A_ID, all_tenants=True)
    await world.seed_grant(Grant(new_grant_id(), group_id, target, GrantRole.ADMIN))


@ON_EVERY_STORE
async def test_an_all_tenants_admin_that_was_removed_cannot_put_itself_back(
    admin_world: AdminWorld,
) -> None:
    """It is still admin of its own tenant, which is not enough to join an ALL group again.

    The service checked it as an ALL admin before the removal. Kills the mutant: only the
    actor's tenant grant re-checked, so it regains every tenant.
    """
    actor, everywhere = _actor(admin_world), NewGroup(TENANT_A_ID, new_group_id(), "All-Admins")
    joins = NewMembership(TENANT_A_ID, everywhere.group_id, admin_world.user_id("acl.admin"))
    await admin_world.store.apply(everywhere, actor=OPERATOR, at=AT)
    await _give_all_tenants(admin_world, everywhere.group_id)
    await admin_world.store.apply(joins, actor=OPERATOR, at=AT)
    invited = NewMembership(TENANT_A_ID, everywhere.group_id, admin_world.user_id("nogroup.user"))
    assert await admin_world.store.apply(invited, actor=actor, at=AT)
    removal = MembershipRemoval(TENANT_A_ID, everywhere.group_id, joins.user_id)
    await admin_world.store.apply(removal, actor=OPERATOR, at=AT)

    await _not_found(admin_world, joins, actor)


@ON_EVERY_STORE
async def test_a_tenant_admin_changes_nothing_of_a_principal_that_gained_all_tenants(
    admin_world: AdminWorld,
) -> None:
    """Each change names HR, its member or that member's key, once HR holds an ALL grant.

    Kills the mutants: any kind of change left out of the re-check. A key issued to a
    member of HR, or HR's grants or members changed, would reach past the actor's tenant.
    """
    actor, readers = _actor(admin_world), admin_world.group_id("HR")
    member, key_id = admin_world.user_id("hr.user"), admin_world.key_id("hr.user")
    owner = Caller(CallerKind.USER, member, TENANT_A_ID)
    held = await admin_world.store.list_grants(TENANT_A_ID, group_id=readers, limit=9, after=None)
    internal = ResourceRef(TENANT_A_ID, canary_project_id(PROJECT_INTERNAL))
    await _give_all_tenants(admin_world, readers)

    for change in (
        NewMembership(TENANT_A_ID, readers, admin_world.user_id("nogroup.user")),
        MembershipRemoval(TENANT_A_ID, readers, member),
        GroupDeletion(TENANT_A_ID, readers),
        _admin_grant(readers, internal),
        GrantRevocation(TENANT_A_ID, held.items[0].grant_id),
        _key_issue(owner),
        KeyRevocation(TENANT_A_ID, key_id, "left"),
        KeyRotation(TENANT_A_ID, key_id, _key_issue(owner), grace_ends_at=AT),
    ):
        await _not_found(admin_world, change, actor)


@ON_EVERY_STORE
async def test_a_project_admin_is_held_to_its_project(admin_world: AdminWorld) -> None:
    """A project-A admin may grant and revoke on project A, and nothing wider.

    Kills the mutants: every change checked against the whole tenant, which refuses its own
    project; and a grant, or a stored grant to revoke, checked against nothing.
    """
    group_id, user_id = new_group_id(), admin_world.user_id("nogroup.user")
    project_a = ResourceRef(TENANT_A_ID, canary_project_id(PROJECT_A))
    internal = ResourceRef(TENANT_A_ID, canary_project_id(PROJECT_INTERNAL))
    for setup in (
        NewGroup(TENANT_A_ID, group_id, "Project-A-Admins"),
        NewMembership(TENANT_A_ID, group_id, user_id),
        _admin_grant(group_id, project_a),
    ):
        await admin_world.store.apply(setup, actor=OPERATOR, at=AT)
    actor = _actor(admin_world, "nogroup.user")
    readers = admin_world.group_id("HR")
    own_project = NewGrant(Grant(new_grant_id(), readers, project_a, GrantRole.READER))
    wider = NewGroup(TENANT_A_ID, new_group_id(), "Wider")
    elsewhere = NewGrant(Grant(new_grant_id(), readers, internal, GrantRole.READER))

    assert await admin_world.store.apply(own_project, actor=actor, at=AT)
    assert await admin_world.store.apply(
        GrantRevocation(TENANT_A_ID, own_project.grant.grant_id), actor=actor, at=AT
    )
    assert (await _refused(admin_world, elsewhere, actor)).forbidden
    assert (await _refused(admin_world, wider, actor)).forbidden
    await admin_world.store.apply(elsewhere, actor=OPERATOR, at=AT)
    revocation = GrantRevocation(TENANT_A_ID, elsewhere.grant.grant_id)
    assert (await _refused(admin_world, revocation, actor)).forbidden


@ON_EVERY_STORE
@pytest.mark.parametrize("behind", [0, 5], ids=["same-instant", "clock-behind"])
async def test_a_key_rotated_as_soon_as_it_is_issued_still_ends(
    admin_world: AdminWorld, behind: int
) -> None:
    """The rotating process's clock can be at or behind the moment the key was created.

    The database refuses a key that expires no later than it was created, so the rotation
    used to fail as a missing reference and leave the old key live. Kills the mutant: the
    grace end stored as it is.
    """
    owner = Caller(CallerKind.USER, admin_world.user_id("nogroup.user"), TENANT_A_ID)
    old, new = _key_issue(owner), _key_issue(owner)
    await admin_world.store.apply(old, actor=OPERATOR, at=AT)
    rotated_at = AT - timedelta(seconds=behind)
    rotation = KeyRotation(TENANT_A_ID, old.key_id, new, grace_ends_at=rotated_at)

    assert await admin_world.store.apply(rotation, actor=OPERATOR, at=rotated_at)

    ended = await admin_world.store.find_key(TENANT_A_ID, old.key_id)
    assert ended is not None
    assert AT < ended.expires_at <= AT + timedelta(seconds=1)


class _HeldStore(SqlAccessAdminStore):
    """A store whose first change stays uncommitted, its locks held, until ``release`` is set."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(sessions)
        self.written = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        async with super()._transaction() as session:
            yield session
            self.written.set()
            await self.release.wait()


async def _wait_until_blocked(engine: AsyncEngine) -> None:
    """Return once a session of this database waits for a lock another session holds."""
    blocked = sa.text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
    )
    while True:
        async with engine.connect() as connection:
            if await connection.scalar(blocked):
                return
        await asyncio.sleep(0.01)


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
@pytest.mark.parametrize("taken_away", ["membership", "grant"])
async def test_an_admin_being_removed_cannot_land_a_change_behind_the_removal(
    taken_away: str, acl_postgres_url: sa.URL
) -> None:
    """The admin's own re-add, sent while its removal is still open, is refused.

    The removal has written but not committed when the re-add starts, so the re-add waits,
    then must see the committed removal. Kills the mutants: the re-check left out, so the
    waiting insert lands and the removed admin is back; and the re-check made before the
    tenant lock, so it still reads the access that the open removal takes away.
    """
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    try:
        world = await SqlCanaryWorld.seed(
            engine, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
        )
        held = _HeldStore(create_session_factory(engine))
        store = SqlAccessAdminStore(create_session_factory(engine))
        admins, user_id = world.group_id(ADMINS), world.user_id("acl.admin")
        (grant,) = (
            await store.list_grants(TENANT_A_ID, group_id=admins, limit=9, after=None)
        ).items
        removal, undo = _removal_and_undo(taken_away, admins, user_id, grant)
        await _add_second_admin(store)
        async with asyncio.timeout(HANG_GUARD_SECONDS):
            removing = asyncio.create_task(held.apply(removal, actor=OPERATOR, at=AT))
            await held.written.wait()
            undoing = asyncio.create_task(store.apply(undo, actor=_actor(world), at=AT))
            await _wait_until_blocked(engine)
            held.release.set()
            assert await removing
            with pytest.raises(HarborError) as refusal:
                await undoing

        reader = SqlPermissionReader(engine, timeout=timedelta(seconds=5))
        _, grants = await reader.caller_grants(Caller(CallerKind.USER, user_id, TENANT_A_ID))
        assert isinstance(refusal.value, HarborAuthError)
        assert refusal.value.forbidden
        assert grants == ()
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_a_key_that_expires_while_its_change_waits_changes_nothing(
    acl_postgres_url: sa.URL,
) -> None:
    """The wait for the tenant counts: the key must be live when the change is made.

    Kills the mutant: the expiry compared with the time taken before the wait, so a key
    still changes access for as long as another change holds the tenant.
    """
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    try:
        world = await SqlCanaryWorld.seed(
            engine, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
        )
        await world.set_key_expiry("acl.admin", AT + timedelta(seconds=0.3))
        sessions = create_session_factory(engine)
        held, store = _HeldStore(sessions), SqlAccessAdminStore(sessions)
        async with asyncio.timeout(HANG_GUARD_SECONDS):
            first = asyncio.create_task(held.apply(_new_group(), actor=OPERATOR, at=AT))
            await held.written.wait()
            late = NewGroup(TENANT_A_ID, new_group_id(), "Late")
            waiting = asyncio.create_task(store.apply(late, actor=_actor(world), at=AT))
            await _wait_until_blocked(engine)
            await asyncio.sleep(0.4)
            held.release.set()
            await first
            with pytest.raises(HarborAuthError) as refusal:
                await waiting
    finally:
        await engine.dispose()

    assert not refusal.value.forbidden


def _removal_and_undo(
    taken_away: str, admins: GroupId, user_id: UserId, grant: Grant
) -> tuple[AccessChange, AccessChange]:
    """Return how an admin loses its access, and the change with which it would take it back."""
    if taken_away == "membership":
        return (
            MembershipRemoval(TENANT_A_ID, admins, user_id),
            NewMembership(TENANT_A_ID, admins, user_id),
        )
    return GrantRevocation(TENANT_A_ID, grant.grant_id), _admin_grant(admins, grant.target)


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_revoking_an_owner_reaches_the_key_a_rotation_is_replacing(
    acl_postgres_url: sa.URL,
) -> None:
    """An offboarding sent while a rotation is still open also revokes the new key.

    Kills the mutant: the operator's revocation made without the tenant lock, so it sees
    only the old key, and the replacement stays live and is missing from the answer.
    """
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    try:
        world = await SqlCanaryWorld.seed(
            engine, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
        )
        sessions = create_session_factory(engine)
        held, manager = _HeldStore(sessions), SqlApiKeyManager(sessions)
        owner = Caller(CallerKind.USER, world.user_id("hr.user"), TENANT_A_ID)
        old_key, new = world.key_id("hr.user"), _key_issue(owner)
        rotation = KeyRotation(TENANT_A_ID, old_key, new, grace_ends_at=AT + timedelta(days=1))
        async with asyncio.timeout(HANG_GUARD_SECONDS):
            rotating = asyncio.create_task(held.apply(rotation, actor=_actor(world), at=AT))
            await held.written.wait()
            revoking = asyncio.create_task(
                manager.revoke_by_owner(
                    TENANT_A_ID,
                    owner.principal_id,
                    at=AT,
                    by="op",
                    reason="left",
                    context=StorageOperationContext.for_access(
                        AccessContext(principal_id="op", tenant_id=TENANT_A_ID)
                    ),
                )
            )
            await _wait_until_blocked(engine)
            held.release.set()
            await rotating
            revoked = await revoking
    finally:
        await engine.dispose()

    assert set(revoked) == {old_key, new.key_id}


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_a_member_added_to_a_group_being_deleted_names_the_group(
    acl_postgres_url: sa.URL,
) -> None:
    """The loser of the race learns which reference is gone, so the caller gets its 404.

    Kills the mutant: changes that do not take turns, where the foreign key refuses the
    member without saying which reference failed.
    """
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    try:
        world = await SqlCanaryWorld.seed(
            engine, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
        )
        sessions = create_session_factory(engine)
        held, store, group = _HeldStore(sessions), SqlAccessAdminStore(sessions), _new_group()
        await store.apply(group, actor=OPERATOR, at=AT)
        deletion = GroupDeletion(TENANT_A_ID, group.group_id)
        member = NewMembership(TENANT_A_ID, group.group_id, world.user_id("nogroup.user"))
        async with asyncio.timeout(HANG_GUARD_SECONDS):
            deleting = asyncio.create_task(held.apply(deletion, actor=OPERATOR, at=AT))
            await held.written.wait()
            adding = asyncio.create_task(store.apply(member, actor=OPERATOR, at=AT))
            await _wait_until_blocked(engine)
            held.release.set()
            await deleting
            with pytest.raises(UnknownReferenceError) as refusal:
                await adding
    finally:
        await engine.dispose()

    assert refusal.value.details == {"field": "group_id"}
