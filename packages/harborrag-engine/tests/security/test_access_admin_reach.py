"""Admin reach over an in-memory store: ALL groups, grant paging, rotation and outages."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborInUseError,
    HarborNotFoundError,
)
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GrantId,
    GroupId,
    TenantId,
    new_grant_id,
)
from harborrag_core.security.access_admin import MAX_ADMIN_PAGE_LIMIT, AdminPage
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    CANARY_ISSUED_AT,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_B,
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
from harborrag_engine.security import AccessAdminOptions, AccessAdminService

from .admin_world import (
    TENANT,
    AdminWorld,
    DelegatingReader,
    assert_identical_not_found,
    bootstrap,
    build_world,
    corpus_world,
    grant_of,
    loaded_access,
    store_state,
)
from .fake_clock import FakeClock

pytestmark = [pytest.mark.unit, pytest.mark.acl]

PROJECT_A_REF = ResourceRef(TENANT, canary_project_id(PROJECT_A))


def _late_grant_id(order: int) -> GrantId:
    """Return a grant ID that sorts after every random one, in ``order``."""
    return GrantId(f"gnt_{'f' * 8}{order:024x}")


async def _walk_grants(
    world: AdminWorld, actor: CallerAccess, *, limit: int
) -> list[AdminPage[Grant]]:
    """Return every page of ``list_grants`` from the first, following ``next_cursor``."""
    pages: list[AdminPage[Grant]] = []
    cursor: str | None = None
    while len(pages) < 20:
        page = await world.admin.list_grants(actor, group_id=None, limit=limit, cursor=cursor)
        pages.append(page)
        if page.next_cursor is None:
            return pages
        cursor = page.next_cursor
    raise AssertionError("list_grants kept returning a cursor")


_PROJECT_A_SOURCES = ("employees", "recruiting", "tech", "finance")


async def _project_admin_over_known_layout(
    reader_grants: int = 2,
) -> tuple[AdminWorld, CallerAccess, list[Grant]]:
    """Return a project-A admin and the grants it covers, after one it does not.

    The store holds, by grant ID: the bootstrap tenant admin grant (not covered), then
    the project-A admin grant and ``reader_grants`` project-A source grants (covered).
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    first = await bootstrap(world)
    admin = await world.access.context_for_key(first.key.raw_key)
    user_id = await world.admin.add_user(
        admin, email="project.admin@example.com", display_name="Project Admin"
    )
    admins = await world.admin.create_group(admin, name="Project-A-Admins")
    readers = await world.admin.create_group(admin, name="Readers")
    await world.admin.add_member(admin, group_id=admins, user_id=user_id)
    covered = [Grant(_late_grant_id(1), admins, PROJECT_A_REF, GrantRole.ADMIN)] + [
        Grant(
            _late_grant_id(2 + index),
            readers,
            ResourceRef(
                TENANT,
                canary_project_id(PROJECT_A),
                canary_source_id(_PROJECT_A_SOURCES[index % len(_PROJECT_A_SOURCES)]),
            ),
            GrantRole.READER,
        )
        for index in range(reader_grants)
    ]
    for grant in covered:
        world.store.seed_grant(grant)
    key = await world.admin.issue_key(
        admin,
        owner=Caller(CallerKind.USER, user_id, TENANT),
        name="project-admin",
        lifetime=timedelta(days=1),
    )
    stored: list[GrantId] = []
    after: str | None = None
    while True:
        page = await world.store.list_grants(TENANT, group_id=None, limit=100, after=after)
        stored.extend(grant.grant_id for grant in page.items)
        if page.next_cursor is None:
            break
        after = page.next_cursor
    assert stored == [first.grant_id] + [grant.grant_id for grant in covered]
    return world, await world.access.context_for_key(key.raw_key), covered


@pytest.mark.asyncio
async def test_list_grants_pages_resume_after_the_last_returned_grant() -> None:
    """Two per page: the second covered grant sits inside a store page and a third follows.

    The walk returns each covered grant once, in order, and every page but the last is full.

    Mutants killed: the next cursor ignores the rest of the store page (B), and the cursor
    jumps to the store page's last row (C). Either one loses the third grant.
    """
    world, actor, covered = await _project_admin_over_known_layout()

    pages = await _walk_grants(world, actor, limit=2)

    assert [grant for page in pages for grant in page.items] == covered
    assert [len(page.items) for page in pages] == [2, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit", [99, 100], ids=["page-ends-on-store-page-end", "page-spans-two-store-pages"]
)
async def test_list_grants_walks_more_grants_than_one_store_page(limit: int) -> None:
    """A walk over 150 covered grants, after one hidden row, lists each once, in order.

    Store pages hold 100 rows. At 99 per page, the first page ends on the last row of the
    first store page, with more rows after it. At 100 per page, the first page needs a
    second store page.

    Mutants killed: "more rows follow" ignores the store's next cursor (BP), which ends the
    walk after 99 grants at 99 per page; and only the first store page is read (E), which
    ends it after 99 grants at 100 per page.
    """
    world, actor, covered = await _project_admin_over_known_layout(reader_grants=149)
    assert len(covered) > MAX_ADMIN_PAGE_LIMIT

    pages = await _walk_grants(world, actor, limit=limit)

    assert [grant for page in pages for grant in page.items] == covered
    assert all(len(page.items) == limit for page in pages[:-1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "visible_follows", [False, True], ids=["only-a-hidden-one-follows", "a-visible-one-follows"]
)
async def test_list_grants_has_a_cursor_only_when_a_grant_the_actor_may_see_follows(
    *, visible_follows: bool
) -> None:
    """A full page of a group's grants, then one on a project the actor does not administer.

    Mutant killed: the cursor set from the store's next row, which tells a project admin that
    the group has access elsewhere and sends it to an empty page.
    """
    world, actor, covered = await _project_admin_over_known_layout()
    shown = covered[1:]
    readers = shown[0].group_id
    elsewhere = ResourceRef(TENANT, canary_project_id(PROJECT_INTERNAL))
    world.store.seed_grant(Grant(_late_grant_id(90), readers, elsewhere, GrantRole.READER))
    if visible_follows:
        world.store.seed_grant(Grant(_late_grant_id(91), readers, PROJECT_A_REF, GrantRole.READER))

    page = await world.admin.list_grants(actor, group_id=readers, limit=len(shown), cursor=None)

    assert page.items == tuple(shown)
    assert page.next_cursor == (shown[-1].grant_id if visible_follows else None)


@pytest.mark.asyncio
async def test_rotate_key_forgets_the_old_keys_cached_context() -> None:
    """An emergency rotation, with no grace, stops the old key at once in this process.

    The clock stays inside the cache TTL, so only ``forget_key`` can drop the cached context.

    Mutant killed: ``rotate_key`` does not call ``forget_key`` (D).
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    old_raw = world.raw_keys["hr.user"]
    await world.access.context_for_key(old_raw)
    world.clock.advance(1)

    new = await world.admin.rotate_key(
        actor,
        key_id=world.store.key_id("hr.user"),
        grace=timedelta(0),
        lifetime=timedelta(days=1),
    )
    loads = world.store.calls["load_key"]

    with pytest.raises(HarborAuthError):
        await world.access.context_for_key(old_raw)
    assert world.store.calls["load_key"] == loads + 1
    assert (await world.access.context_for_key(new.raw_key)).key_id == new.key_id


@dataclass(frozen=True)
class _AllGroup:
    """A group holding an ALL admin grant, with a member, a service key and a tenant grant.

    Attributes:
        group_id: The group.
        member: A user in the group.
        key_id: A service key the group owns.
        tenant_grant: The group's reader grant on the canary tenant.
    """

    group_id: GroupId
    member: Caller
    key_id: ApiKeyId
    tenant_grant: GrantId


async def _all_group(world: AdminWorld) -> _AllGroup:
    """Build the ``Platform`` group as the tenant admin, then seed its ALL admin grant."""
    admin = await world.actor("acl.admin")
    group_id = await world.admin.create_group(admin, name="Platform")
    member = world.store.user_id("eng.user")
    await world.admin.add_member(admin, group_id=group_id, user_id=member)
    key = await world.admin.issue_key(
        admin,
        owner=Caller(CallerKind.SERVICE, group_id, TENANT),
        name="platform-service",
        lifetime=timedelta(days=1),
    )
    tenant_grant = await world.admin.grant(
        admin, group_id=group_id, target=ResourceRef(TENANT), role=GrantRole.READER
    )
    world.store.seed_grant(
        Grant(new_grant_id(), group_id, ResourceRef(TENANT, all_tenants=True), GrantRole.ADMIN)
    )
    return _AllGroup(group_id, Caller(CallerKind.USER, member, TENANT), key.key_id, tenant_grant)


def _make_all_admin(world: AdminWorld) -> None:
    """Give the ``ACL-Admins`` group an ALL admin grant."""
    world.store.seed_grant(
        Grant(
            new_grant_id(),
            world.store.group_id("ACL-Admins"),
            ResourceRef(TENANT, all_tenants=True),
            GrantRole.ADMIN,
        )
    )


_GroupCall = Callable[[AdminWorld, CallerAccess, _AllGroup], Awaitable[object]]

_ALL_GROUP_CALLS: dict[str, _GroupCall] = {
    "add_member": lambda w, a, g: w.admin.add_member(
        a, group_id=g.group_id, user_id=w.store.user_id("nogroup.user")
    ),
    "remove_member": lambda w, a, g: w.admin.remove_member(
        a, group_id=g.group_id, user_id=w.store.user_id("eng.user")
    ),
    "delete_group": lambda w, a, g: w.admin.delete_group(a, group_id=g.group_id),
    "list_members": lambda w, a, g: w.admin.list_members(
        a, group_id=g.group_id, limit=10, cursor=None
    ),
    "issue_key": lambda w, a, g: w.admin.issue_key(
        a,
        owner=Caller(CallerKind.SERVICE, g.group_id, TENANT),
        name="second-platform-key",
        lifetime=timedelta(days=1),
    ),
    "rotate_key": lambda w, a, g: w.admin.rotate_key(
        a, key_id=g.key_id, grace=timedelta(0), lifetime=timedelta(days=1)
    ),
    "revoke_key": lambda w, a, g: w.admin.revoke_key(a, key_id=g.key_id, reason="rotated out"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(_ALL_GROUP_CALLS))
async def test_group_holding_an_all_grant_is_not_found_for_a_tenant_admin(method: str) -> None:
    """A tenant admin cannot reach a group holding an ALL grant, nor the keys it owns.

    The answer is the same 404 as for an unknown group, and nothing is written.

    Mutant killed: the ALL-group check removed, so a tenant admin joins the ALL group (or
    takes its service key) and gains ALL admin.
    """
    world = corpus_world()
    platform = await _all_group(world)
    actor = await world.actor("acl.admin")
    before = store_state(world.store)
    applies = world.store.calls["apply"]

    with pytest.raises(HarborNotFoundError) as raised:
        await _ALL_GROUP_CALLS[method](world, actor, platform)

    assert_identical_not_found(raised.value)
    assert store_state(world.store) == before
    assert world.store.calls["apply"] == applies


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(_ALL_GROUP_CALLS))
async def test_all_admin_manages_a_group_holding_an_all_grant(method: str) -> None:
    """An admin holding an ALL admin grant may manage the ALL group and its keys.

    The group still has members, grants and a key, so deleting it is refused as in use,
    which shows the request reached the store.

    Mutant killed: the ALL admin exemption removed, so nobody can manage an ALL group.
    """
    world = corpus_world()
    platform = await _all_group(world)
    _make_all_admin(world)
    actor = await world.actor("acl.admin")

    if method == "delete_group":
        with pytest.raises(HarborInUseError) as in_use:
            await _ALL_GROUP_CALLS[method](world, actor, platform)
        assert platform.key_id in in_use.value.details["key_ids"]
        return
    await _ALL_GROUP_CALLS[method](world, actor, platform)


@pytest.mark.asyncio
async def test_list_grants_hides_every_grant_of_a_group_holding_an_all_grant() -> None:
    """A tenant admin does not see the ALL group's grants; an ALL admin sees them all.

    Mutant killed: ``list_grants`` without the ALL-group filter, so the group's tenant grant
    is listed to a tenant admin.
    """
    world = corpus_world()
    platform = await _all_group(world)
    actor = await world.actor("acl.admin")

    page = await world.admin.list_grants(actor, group_id=None, limit=100, cursor=None)

    assert platform.group_id not in {grant.group_id for grant in page.items}
    assert (
        len(page.items)
        == len((await world.store.list_grants(TENANT, group_id=None, limit=100, after=None)).items)
        - 2
    )
    _make_all_admin(world)
    page = await world.admin.list_grants(actor, group_id=platform.group_id, limit=100, cursor=None)
    assert platform.tenant_grant in {grant.grant_id for grant in page.items}
    assert any(grant.target.all_tenants for grant in page.items)


_TECH_TARGET = ResourceRef(TENANT, canary_project_id(PROJECT_A), canary_source_id("tech"))

_ALL_PRINCIPAL_CALLS: dict[str, _GroupCall] = {
    "issue_user_key": lambda w, a, g: w.admin.issue_key(
        a, owner=g.member, name="member-laptop", lifetime=timedelta(days=1)
    ),
    "rotate_user_key": lambda w, a, g: w.admin.rotate_key(
        a, key_id=w.store.key_id("eng.user"), grace=timedelta(0), lifetime=timedelta(days=1)
    ),
    "revoke_user_key": lambda w, a, g: w.admin.revoke_key(
        a, key_id=w.store.key_id("eng.user"), reason="left the company"
    ),
    "grant": lambda w, a, g: w.admin.grant(
        a, group_id=g.group_id, target=_TECH_TARGET, role=GrantRole.READER
    ),
    "revoke_grant": lambda w, a, g: w.admin.revoke_grant(a, grant_id=g.tenant_grant),
    "explain_user": lambda w, a, g: w.admin.explain(
        a,
        user_id=w.store.user_id("eng.user"),
        document_id=w.store.document("employees", CANARY_DOCUMENT_NAME).document_id,
    ),
}
_USER_CALLS = ["issue_user_key", "rotate_user_key", "revoke_user_key", "explain_user"]
_GRANT_CALLS = ["grant", "revoke_grant"]


async def _assert_not_found_and_nothing_written(
    world: AdminWorld, call: Callable[[], Awaitable[object]]
) -> None:
    """Assert ``call`` answers the identical 404 and leaves the store as it was."""
    before = store_state(world.store)
    applies = world.store.calls["apply"]

    with pytest.raises(HarborNotFoundError) as raised:
        await call()

    assert_identical_not_found(raised.value)
    assert store_state(world.store) == before
    assert world.store.calls["apply"] == applies


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _USER_CALLS)
async def test_user_in_an_all_group_is_not_found_for_a_tenant_admin(method: str) -> None:
    """A tenant admin cannot reach a user who is in an ALL group: keys or ``explain``.

    A new or rotated key would act with the user's ALL admin grant, and ``explain`` would
    name the hidden ALL grant.

    Mutants killed: the user branch of the owner check removed (only group owners checked),
    so the tenant admin gets a key that acts with ALL admin; and ``explain`` without its
    ALL check, so it reveals the hidden ALL grant.
    """
    world = corpus_world()
    platform = await _all_group(world)
    actor = await world.actor("acl.admin")

    await _assert_not_found_and_nothing_written(
        world, lambda: _ALL_PRINCIPAL_CALLS[method](world, actor, platform)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _GRANT_CALLS)
async def test_grant_naming_an_all_group_is_not_found_for_a_tenant_admin(method: str) -> None:
    """A tenant admin cannot grant to, or revoke an ordinary grant of, an ALL group.

    Mutant killed: the group check removed from ``grant`` or ``revoke_grant``, so the tenant
    admin changes what an ALL group holds.
    """
    world = corpus_world()
    platform = await _all_group(world)
    actor = await world.actor("acl.admin")

    await _assert_not_found_and_nothing_written(
        world, lambda: _ALL_PRINCIPAL_CALLS[method](world, actor, platform)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _USER_CALLS + _GRANT_CALLS)
async def test_all_admin_manages_keys_and_grants_of_all_principals(method: str) -> None:
    """An admin holding an ALL admin grant may do each of these; each change is audited.

    Mutant killed: the ALL admin exemption removed, so nobody can manage them.
    """
    world = corpus_world()
    platform = await _all_group(world)
    _make_all_admin(world)
    actor = await world.actor("acl.admin")
    audit_before = len(world.store.audit)

    await _ALL_PRINCIPAL_CALLS[method](world, actor, platform)

    assert len(world.store.audit) == audit_before + (0 if method == "explain_user" else 1)


class _StuckGrantStore:
    """An admin store whose grant pages never advance: each names the same next cursor.

    Args:
        grant: The one grant every page holds; its ID is every page's next cursor.

    Attributes:
        limits: Page size of each ``list_grants`` call.
    """

    limits: list[int]

    def __init__(self, grant: Grant) -> None:
        self.limits = []
        self._grant = grant

    async def list_grants(
        self, tenant_id: TenantId, *, group_id: GroupId | None, limit: int, after: str | None
    ) -> AdminPage[Grant]:
        self.limits.append(limit)
        if len(self.limits) > 20:
            raise AssertionError("list_grants kept reading a store that never advances")
        return AdminPage(items=(self._grant,), next_cursor=self._grant.grant_id)


@pytest.mark.asyncio
async def test_list_grants_fails_fast_on_a_store_page_that_does_not_advance() -> None:
    """Store pages are read at the largest page size, and a stuck cursor is an outage.

    Mutants killed: store pages read at the caller's ``limit``, and the cursor guard
    removed, which loops on a store that breaks its contract.
    """
    store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    uncovered = Grant(
        new_grant_id(), store.group_id("HR"), ResourceRef(TenantId(TENANT_B)), GrantRole.READER
    )
    stuck = _StuckGrantStore(uncovered)
    admin = AccessAdminService(
        store,
        stuck,  # type: ignore[arg-type]  # only list_grants is needed
        AccessAdminOptions(environment="dev"),
        forget_key=lambda key_id: None,
        clock=FakeClock().wall,
    )
    actor = await loaded_access(store, "acl.admin")

    with pytest.raises(HarborAuthorizationUnavailableError):
        await admin.list_grants(actor, group_id=None, limit=1, cursor=None)

    assert stuck.limits == [MAX_ADMIN_PAGE_LIMIT, MAX_ADMIN_PAGE_LIMIT]


class _OthersUnavailableReader(DelegatingReader):
    """A reader that answers the actor's own grants and fails every other principal's.

    Args:
        store: Store to answer from.
        actor: The one caller whose grants are still answered.
    """

    def __init__(self, store: InMemoryAccessStore, actor: Caller) -> None:
        super().__init__(store)
        self._actor = actor

    async def caller_grants(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        """Answer the actor's grants; fail as unavailable for anyone else."""
        if caller != self._actor:
            raise HarborAuthorizationUnavailableError("permission store unavailable")
        return await super().caller_grants(caller)


@dataclass(frozen=True)
class _OutageCase:
    """A tenant admin's service over a reader that fails every principal but the admin.

    Attributes:
        store: The in-memory store, used as the admin store.
        admin: Admin service under test.
        actor: The tenant admin.
        empty_group: A group with no grants, members or keys.
        hr_employees_grant: HR's reader grant on EMPLOYEES.
    """

    store: InMemoryAccessStore
    admin: AccessAdminService
    actor: CallerAccess
    empty_group: GroupId
    hr_employees_grant: GrantId


_PRINCIPAL_READS: dict[str, Callable[[_OutageCase], Awaitable[object]]] = {
    "add_member": lambda c: c.admin.add_member(
        c.actor, group_id=c.store.group_id("HR"), user_id=c.store.user_id("nogroup.user")
    ),
    "remove_member": lambda c: c.admin.remove_member(
        c.actor, group_id=c.store.group_id("HR"), user_id=c.store.user_id("hr.user")
    ),
    "delete_group": lambda c: c.admin.delete_group(c.actor, group_id=c.empty_group),
    "list_members": lambda c: c.admin.list_members(
        c.actor, group_id=c.store.group_id("HR"), limit=10, cursor=None
    ),
    "issue_user_key": lambda c: c.admin.issue_key(
        c.actor,
        owner=Caller(CallerKind.USER, c.store.user_id("nogroup.user"), TENANT),
        name="during-outage",
        lifetime=timedelta(days=1),
    ),
    "issue_group_key": lambda c: c.admin.issue_key(
        c.actor,
        owner=Caller(CallerKind.SERVICE, c.store.group_id("Workflow-Service"), TENANT),
        name="during-outage",
        lifetime=timedelta(days=1),
    ),
    "revoke_key": lambda c: c.admin.revoke_key(
        c.actor, key_id=c.store.key_id("hr.user"), reason="left the company"
    ),
    "rotate_key": lambda c: c.admin.rotate_key(
        c.actor, key_id=c.store.key_id("hr.user"), grace=timedelta(0), lifetime=timedelta(days=1)
    ),
    "grant": lambda c: c.admin.grant(
        c.actor, group_id=c.store.group_id("HR"), target=_TECH_TARGET, role=GrantRole.READER
    ),
    "revoke_grant": lambda c: c.admin.revoke_grant(c.actor, grant_id=c.hr_employees_grant),
    "list_grants": lambda c: c.admin.list_grants(c.actor, group_id=None, limit=10, cursor=None),
    "explain": lambda c: c.admin.explain(
        c.actor,
        user_id=c.store.user_id("hr.user"),
        document_id=c.store.document("employees", CANARY_DOCUMENT_NAME).document_id,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(_PRINCIPAL_READS))
async def test_principal_reads_fail_closed(method: str) -> None:
    """If another principal's grants cannot be read, the call is unavailable and writes nothing.

    Mutant killed: ``_holds_all_grant`` answers "holds no ALL grant" on an outage (FO). A
    tenant admin could then join an ALL group or mint its keys while the store is down.
    ``explain`` reads its subject's grants directly, so it fails closed without that helper.
    """
    store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    actor = await loaded_access(store, "acl.admin")
    admin = AccessAdminService(
        _OthersUnavailableReader(store, actor.caller),
        store,
        AccessAdminOptions(environment="dev"),
        forget_key=lambda key_id: None,
        clock=FakeClock().wall,
    )
    case = _OutageCase(
        store,
        admin,
        actor,
        empty_group=await admin.create_group(actor, name="Empty"),
        hr_employees_grant=await grant_of(store, "HR", canary_source_id("employees")),
    )
    before = store_state(store)
    applies = store.calls["apply"]

    with pytest.raises(HarborAuthorizationUnavailableError):
        await _PRINCIPAL_READS[method](case)

    assert store_state(store) == before
    assert store.calls["apply"] == applies
