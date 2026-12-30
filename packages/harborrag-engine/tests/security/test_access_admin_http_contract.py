"""What the HTTP admin routes rely on: the fresh key check, 404 before 403, cursors and reasons."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
)
from harborrag_core.ports.access import LoadedKey
from harborrag_core.schemas.ids import ApiKeyId, GroupId, TenantId, new_grant_id, new_group_id
from harborrag_core.security.access_admin import AccessChange, AdminPage, AuditActor
from harborrag_core.security.canary_corpus import CANARY_CORPUS, CANARY_ISSUED_AT, TENANT_B
from harborrag_core.security.grants import CallerAccess, Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import (
    ADMIN_API_REVOCATION_REASON,
    AccessAdminOptions,
    AccessAdminService,
)

from .admin_world import (
    ADMIN_CHANGES,
    LISTINGS,
    TENANT,
    AdminWorld,
    DelegatingReader,
    admin_inputs,
    assert_identical_not_found,
    corpus_world,
    loaded_access,
    store_state,
)
from .fake_clock import FakeClock

pytestmark = [pytest.mark.unit, pytest.mark.acl]

INVALID_CREDENTIALS = "missing or invalid credentials"

_AdminCall = Callable[[AdminWorld, CallerAccess], Awaitable[object]]


async def _admin_calls(world: AdminWorld) -> dict[str, _AdminCall]:
    """Return every admin method that takes an actor, each with inputs it would accept."""
    inputs = await admin_inputs(world)
    calls: dict[str, _AdminCall] = {
        name: lambda w, a, change=change: change(w.admin, a, inputs)
        for name, change in ADMIN_CHANGES.items()
    }
    calls.update(LISTINGS)
    calls["list_grants_of_group"] = lambda w, a: w.admin.list_grants(
        a, group_id=inputs.hr, limit=10, cursor=None
    )
    return calls


ADMIN_METHODS = [*ADMIN_CHANGES, *LISTINGS, "list_grants_of_group"]


def _assert_bad_key(error: HarborAuthError) -> None:
    """Assert the 401 every refused actor key gets, with no store error chained to it."""
    assert type(error) is HarborAuthError
    assert error.forbidden is False
    assert str(error) == INVALID_CREDENTIALS
    assert error.__cause__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ADMIN_METHODS)
async def test_admin_call_refused_once_the_actors_key_is_revoked_elsewhere(method: str) -> None:
    """A revoked admin key stops at once, though this process still caches its context.

    The key is revoked in the store, as another replica or the CLI does, so nothing here
    forgets the cached context and the clock stays inside the cache TTL.

    Mutant killed: the actor's key not re-loaded before an admin read or write (PR 4 M4),
    which lets a revoked admin key mint keys for up to 60 s on every other replica.
    """
    world = corpus_world()
    calls = await _admin_calls(world)
    actor = await world.actor("acl.admin")
    world.store.revoke_key("acl.admin", world.clock.now)
    assert await world.actor("acl.admin") == actor
    before = store_state(world.store)
    applies = world.store.calls["apply"]

    with pytest.raises(HarborAuthError) as raised:
        await calls[method](world, actor)

    _assert_bad_key(raised.value)
    assert store_state(world.store) == before
    assert world.store.calls["apply"] == applies


@pytest.mark.asyncio
@pytest.mark.parametrize("method", [name for name in ADMIN_CHANGES if name != "explain"])
async def test_a_change_refused_by_the_store_for_its_actors_key_gets_the_same_401(
    method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key is revoked after the service read it, so only the store's own check sees that.

    Mutant killed: the store's error passed on, which answers this one 401 with another
    message than every other call that a refused key makes.
    """
    world = corpus_world()
    calls = await _admin_calls(world)
    actor = await world.actor("acl.admin")
    apply = world.store.apply

    async def revoked_meanwhile(change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        world.store.revoke_key("acl.admin", at)
        return await apply(change, actor=actor, at=at)

    monkeypatch.setattr(world.store, "apply", revoked_meanwhile)

    with pytest.raises(HarborAuthError) as raised:
        await calls[method](world, actor)

    _assert_bad_key(raised.value)


@pytest.mark.asyncio
async def test_a_change_refused_by_the_store_for_its_actors_role_stays_forbidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutant killed: every refusal of the store's own check answered as a refused key."""
    world = corpus_world()
    actor = await world.actor("acl.admin")
    apply = world.store.apply

    async def removed_meanwhile(change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        world.store.remove_member("acl.admin", "ACL-Admins")
        return await apply(change, actor=actor, at=at)

    monkeypatch.setattr(world.store, "apply", removed_meanwhile)

    with pytest.raises(HarborAuthError) as raised:
        await world.admin.create_group(actor, name="Contractors")

    assert raised.value.forbidden is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expires_in", "allowed"),
    [(timedelta(0), False), (timedelta(seconds=1), True)],
    ids=["expires-now", "expires-in-1s"],
)
async def test_admin_call_refused_from_the_moment_the_actors_key_expires(
    expires_in: timedelta, *, allowed: bool
) -> None:
    """A key that expires now is refused; one that expires a second later still works.

    Mutants killed: the expiry not checked, and ``<`` in place of ``<=``, which accepts a
    key at its expiry instant.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    world.store.set_key_expiry("acl.admin", world.clock.now + expires_in)

    if allowed:
        await world.admin.create_group(actor, name="Contractors")
        return
    with pytest.raises(HarborAuthError) as raised:
        await world.admin.create_group(actor, name="Contractors")
    _assert_bad_key(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unknown_key", "owner_deleted", "another_callers_key"])
async def test_admin_call_refused_for_a_key_that_is_not_the_actors_live_key(case: str) -> None:
    """An unknown key, a key whose owner is gone, or a key of another caller gets 401.

    Mutants killed: a missing key read as valid (it crashes instead), and the key's owner
    not compared with the actor, which lets an actor be audited under a key it does not own.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    if case == "unknown_key":
        actor = replace(actor, key_id=ApiKeyId("0" * 24))
    elif case == "owner_deleted":
        world.store.delete_owner("acl.admin")
    else:
        actor = replace(actor, key_id=world.store.key_id("hr.user"))
    before = store_state(world.store)

    with pytest.raises(HarborAuthError) as raised:
        await world.admin.create_group(actor, name="Contractors")

    _assert_bad_key(raised.value)
    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("key_name", ["nogroup.user", "eng.user"])
@pytest.mark.parametrize("method", ["create_group", "list_grants"])
async def test_revoked_key_answers_401_before_404_or_403(key_name: str, method: str) -> None:
    """A bad key decides first: no grant (404) and no admin grant (403) both become 401.

    Mutant killed: the key checked after the grants, so a revoked key learns whether its
    grants reach the tenant.
    """
    world = corpus_world()
    calls = await _admin_calls(world)
    actor = await world.actor(key_name)
    world.store.revoke_key(key_name, world.clock.now)

    with pytest.raises(HarborAuthError) as raised:
        await calls[method](world, actor)

    _assert_bad_key(raised.value)


@pytest.mark.asyncio
async def test_revoked_key_answers_401_before_a_refused_grant_target() -> None:
    """A revoked key asking for an all-tenant grant gets 401, not the target's 422.

    Mutant killed: ``grant`` checking its target before the key, so a revoked key still
    learns which targets the service refuses.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    world.store.revoke_key("acl.admin", world.clock.now)

    with pytest.raises(HarborAuthError) as raised:
        await world.admin.grant(
            actor,
            group_id=world.store.group_id("HR"),
            target=ResourceRef(TENANT, all_tenants=True),
            role=GrantRole.READER,
        )

    _assert_bad_key(raised.value)


class _KeysUnavailableReader(DelegatingReader):
    """A reader that answers everything but the key lookup."""

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        """Fail as unavailable for every key."""
        raise HarborAuthorizationUnavailableError("permission store unavailable")


@pytest.mark.asyncio
async def test_unreadable_key_refuses_the_change_without_a_fallback() -> None:
    """An outage of the key lookup is 503 and writes nothing.

    Mutant killed: an unreadable key treated as live, falling back to the cached context.
    """
    store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    admin = AccessAdminService(
        _KeysUnavailableReader(store),
        store,
        AccessAdminOptions(environment="dev"),
        forget_key=lambda key_id: None,
        clock=FakeClock().wall,
    )
    actor = await loaded_access(store, "acl.admin")
    before = store_state(store)

    with pytest.raises(HarborAuthorizationUnavailableError):
        await admin.add_user(actor, email="new.hire@example.com", display_name="New Hire")

    assert store_state(store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("key_name", "status"), [("nogroup.user", 404), ("eng.user", 403)])
async def test_list_grants_refuses_no_grant_with_404_before_no_admin_grant_with_403(
    key_name: str, status: int
) -> None:
    """``list_grants`` follows the other methods: no grant in the tenant is the one 404.

    Mutant killed: 403 for a caller holding no grant at all, which tells it the tenant exists.
    """
    world = corpus_world()
    actor = await world.actor(key_name)

    with pytest.raises((HarborNotFoundError, HarborAuthError)) as raised:
        await world.admin.list_grants(actor, group_id=None, limit=10, cursor=None)

    if status == 404:
        assert_identical_not_found(raised.value)
    else:
        assert isinstance(raised.value, HarborAuthError)
        assert raised.value.forbidden is True


def _unknown_group(world: AdminWorld) -> GroupId:
    """Return a well-formed group ID that no tenant has."""
    return new_group_id()


def _other_tenants_group(world: AdminWorld) -> GroupId:
    """Return ``TENANT_B``'s ``B-Staff`` group."""
    return world.store.group_id("B-Staff")


def _group_holding_all_grant(world: AdminWorld) -> GroupId:
    """Seed an ALL reader grant on the ``Engineering`` group and return the group."""
    group_id = world.store.group_id("Engineering")
    world.store.seed_grant(
        Grant(new_grant_id(), group_id, ResourceRef(TENANT, all_tenants=True), GrantRole.READER)
    )
    return group_id


_UNREACHABLE_GROUPS: dict[str, Callable[[AdminWorld], GroupId]] = {
    "unknown": _unknown_group,
    "other_tenant": _other_tenants_group,
    "holds_all_grant": _group_holding_all_grant,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_UNREACHABLE_GROUPS))
async def test_list_grants_of_an_unreachable_group_is_identical_not_found(case: str) -> None:
    """An unknown group, another tenant's group and an ALL group give a tenant admin one 404.

    Mutants killed: the group passed to the store unchecked, which answers an empty page,
    and the ALL check left out of the group check, which answers an empty page for it.
    """
    world = corpus_world()
    group_id = _UNREACHABLE_GROUPS[case](world)
    actor = await world.actor("acl.admin")

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.list_grants(actor, group_id=group_id, limit=10, cursor=None)

    assert_identical_not_found(raised.value)


@pytest.mark.asyncio
async def test_list_grants_of_a_group_without_grants_is_an_empty_page() -> None:
    """A group of the tenant that holds no grant lists nothing, without an error.

    Mutant killed: the group's existence read from its grants, so an empty group is 404.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    group_id = await world.admin.create_group(actor, name="Contractors")

    page = await world.admin.list_grants(actor, group_id=group_id, limit=10, cursor=None)

    assert page == AdminPage((), None)


def _row_id(row: object) -> str:
    """Return the ID a listing pages by; a grant also names its group, so it goes first."""
    for field in ("grant_id", "key_id", "user_id", "group_id"):
        if field in type(row).__dataclass_fields__:
            return str(getattr(row, field))
    raise AssertionError(f"no ID field on {type(row).__name__}")


def _just_after(row_id: str) -> str:
    """Return a well-formed ID of the same kind that sorts right after ``row_id``."""
    prefix, _, digits = row_id.rpartition("_")
    following = format(int(digits, 16) + 1, f"0{len(digits)}x")
    return f"{prefix}_{following}" if prefix else following


_Paged = Callable[[AdminWorld, CallerAccess, str | None], Awaitable[AdminPage[object]]]

_PAGED: dict[str, _Paged] = {
    "list_users": lambda w, a, c: w.admin.list_users(a, limit=100, cursor=c),
    "list_groups": lambda w, a, c: w.admin.list_groups(a, limit=100, cursor=c),
    "list_members": lambda w, a, c: w.admin.list_members(
        a, group_id=w.store.group_id("HR"), limit=100, cursor=c
    ),
    "list_grants": lambda w, a, c: w.admin.list_grants(a, group_id=None, limit=100, cursor=c),
    "list_keys": lambda w, a, c: w.admin.list_keys(a, limit=100, cursor=c),
}


async def _other_tenant_id(world: AdminWorld, method: str) -> str:
    """Return the ID of a row of ``TENANT_B`` of the kind ``method`` pages by."""
    store = world.store
    if method in {"list_users", "list_members"}:
        return str(store.user_id("tenantb.user"))
    if method == "list_groups":
        return str(store.group_id("B-Staff"))
    if method == "list_keys":
        return str(store.key_id("tenantb.user"))
    page = await store.list_grants(TenantId(TENANT_B), group_id=None, limit=10, after=None)
    return str(page.items[0].grant_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(_PAGED))
async def test_cursor_naming_no_row_of_the_tenant_is_only_a_position(method: str) -> None:
    """A well-formed cursor naming no row of the tenant pages from its place in the tenant.

    Another tenant's ID is accepted and shows only the actor's own rows after it, and an
    ID made up just after the first row skips that row alone.

    Mutants killed: such a cursor refused, as the earlier HTTP plan wanted, and such a
    cursor ignored, which restarts at the first row.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    await world.admin.add_member(
        actor, group_id=world.store.group_id("HR"), user_id=world.store.user_id("nogroup.user")
    )
    own = [_row_id(row) for row in (await _PAGED[method](world, actor, None)).items]
    assert len(own) >= 2
    foreign = await _other_tenant_id(world, method)

    after_foreign = await _PAGED[method](world, actor, foreign)
    after_first = await _PAGED[method](world, actor, _just_after(own[0]))

    assert [_row_id(row) for row in after_foreign.items] == [i for i in own if i > foreign]
    assert [_row_id(row) for row in after_first.items] == own[1:]


@pytest.mark.asyncio
async def test_admin_api_revocation_reason_is_the_ruled_text_and_passes_the_bounds() -> None:
    """The fixed reason of the HTTP revoke is the ruled text and passes the reason bounds.

    Mutant killed: a reason the bounds refuse (blank or over 256 characters), which would
    make every HTTP revoke a 422.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    key_id = world.store.key_id("hr.user")

    revoked = await world.admin.revoke_key(actor, key_id=key_id, reason=ADMIN_API_REVOCATION_REASON)

    assert revoked is True
    assert ADMIN_API_REVOCATION_REASON == "revoked through the admin API"
