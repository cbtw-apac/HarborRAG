"""Admin service use cases over an in-memory store: bounds, tenant reach, listings and bootstrap."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import replace
from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    HarborValidationError,
    UnknownReferenceError,
)
from harborrag_core.ports.access import LoadedKey
from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    GroupId,
    TenantId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_admin import (
    AuditAction,
    AuditActor,
    GroupRecord,
    IssuedKey,
    KeyIssue,
)
from harborrag_core.security.access_rules import (
    DenyReason,
    DocumentFacts,
    LocatedResources,
    Narrowing,
)
from harborrag_core.security.api_keys import generate_key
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
from harborrag_engine.security import (
    DEFAULT_ADMIN_GROUP,
    AccessAdminOptions,
    AccessAdminService,
    AccessService,
    AccessServiceOptions,
)

from .admin_world import (
    BOOTSTRAP_OPERATOR,
    LISTINGS,
    TENANT,
    AdminWorld,
    assert_identical_not_found,
    bootstrap,
    bootstrap_request,
    build_world,
    corpus_world,
    deliver_nowhere,
    loaded_access,
    project_a_admin,
    store_state,
)
from .fake_clock import FakeClock

pytestmark = [pytest.mark.unit, pytest.mark.acl]

NOT_FOUND = "not found"
CPM = canary_source_id("cpm")


async def _bootstrapped(group_name: str = DEFAULT_ADMIN_GROUP) -> tuple[AdminWorld, CallerAccess]:
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    first = await bootstrap(world, group_name=group_name)
    return world, await world.access.context_for_key(first.key.raw_key)


@pytest.mark.asyncio
async def test_actor_grants_are_reread_fresh() -> None:
    """A tenant admin whose admin grant was revoked is refused while its context is cached.

    Mutant killed: authorizing on ``actor.grants`` instead of ``reader.caller_grants``.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    _, grants = await world.store.caller_grants(actor.caller)
    (admin_grant,) = grants
    await world.admin.revoke_grant(actor, grant_id=admin_grant.grant_id)
    stale = await world.actor("acl.admin")
    assert admin_grant in stale.grants
    before = store_state(world.store)

    with pytest.raises(HarborNotFoundError):
        await world.admin.add_user(stale, email="new.hire@example.com", display_name="New Hire")

    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("all_tenants", "all-tenant grants cannot be created"),
        ("other_tenant", "grants on another tenant cannot be created"),
    ],
)
async def test_all_tenants_grant_refused(case: str, message: str) -> None:
    """No grant spanning all tenants or naming another tenant is created, each with its reason.

    Mutants killed: the all-tenants and other-tenant check in ``grant`` removed, so the
    ALL target fails inside ``action_outcome`` and the other tenant is answered 404; and
    one message for both refusals, which tells an admin naming another tenant that it
    asked for an all-tenant grant.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    target = {
        "all_tenants": ResourceRef(TENANT, all_tenants=True),
        "other_tenant": ResourceRef(TenantId(TENANT_B)),
    }[case]
    before = store_state(world.store)

    with pytest.raises(HarborValidationError) as raised:
        await world.admin.grant(
            actor, group_id=world.store.group_id("HR"), target=target, role=GrantRole.READER
        )

    assert type(raised.value) is HarborValidationError
    assert str(raised.value) == message
    assert raised.value.details == {"field": "target"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_email_in_other_case_already_exists_naming_user() -> None:
    """Review focus 5, service layer: one person has one email whatever its case.

    Mutant killed: ``add_user`` passes the email without ``normalize_email``.
    """
    world, actor = await _bootstrapped()
    first = await world.admin.add_user(actor, email="hr.user@example.com", display_name="HR")
    before = store_state(world.store)

    with pytest.raises(HarborAlreadyExistsError) as raised:
        await world.admin.add_user(actor, email="HR.User@Example.com", display_name="HR again")

    assert raised.value.details == {"existing_id": first}
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_non_ascii_email_refused() -> None:
    """A non-ASCII email is refused and nothing is written."""
    world, actor = await _bootstrapped()
    before = store_state(world.store)

    with pytest.raises(HarborValidationError) as raised:
        await world.admin.add_user(actor, email="hr.üser@example.com", display_name="HR")

    assert type(raised.value) is HarborValidationError
    assert raised.value.details == {"field": "email"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "accepted"),
    [("", False), ("   ", False), ("x" * 257, False), (f" {'x' * 256} ", True)],
    ids=["empty", "blank", "257-chars", "256-chars-once-stripped"],
)
async def test_revocation_reason_must_be_1_to_256_characters(
    reason: str, *, accepted: bool
) -> None:
    """A revocation reason is 1 to 256 characters once stripped.

    Mutant killed: ``revoke_key`` without its reason bound, so a too-long reason reaches the
    store, which fails with a DataError and answers 503.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    key_id = world.store.key_id("hr.user")
    before = store_state(world.store)

    if accepted:
        assert await world.admin.revoke_key(actor, key_id=key_id, reason=reason) is True
        return
    with pytest.raises(HarborValidationError) as raised:
        await world.admin.revoke_key(actor, key_id=key_id, reason=reason)

    assert raised.value.details == {"field": "reason"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "display_name", "accepted"),
    [
        ("add_user", "   ", False),
        ("add_user", "x" * 257, False),
        ("bootstrap", "x" * 257, False),
        ("add_user", f" {'x' * 256} ", True),
    ],
    ids=["add_user-blank", "add_user-257-chars", "bootstrap-257-chars", "add_user-256-chars"],
)
async def test_display_name_must_be_1_to_256_characters(
    call: str, display_name: str, *, accepted: bool
) -> None:
    """A display name is 1 to 256 characters once stripped, and is stored stripped.

    Mutant killed: ``_new_user`` without its display-name bound, so a too-long name reaches
    the store, which fails with a DataError and answers 503.
    """
    if call == "bootstrap":
        world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))

        async def attempt() -> object:
            request = replace(bootstrap_request(), display_name=display_name)
            return await world.admin.bootstrap_admin(request, deliver=deliver_nowhere)

    else:
        world, actor = await _bootstrapped()

        async def attempt() -> object:
            return await world.admin.add_user(
                actor, email="new.hire@example.com", display_name=display_name
            )

    before = store_state(world.store)

    if accepted:
        await attempt()
        users = await world.store.list_users(TENANT, limit=100, after=None)
        assert display_name.strip() in {user.display_name for user in users.items}
        return
    with pytest.raises(HarborValidationError) as raised:
        await attempt()

    assert raised.value.details == {"field": "display_name"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operator", "accepted"),
    [("   ", False), ("o" * 144, False), (f" {'o' * 143} ", True)],
    ids=["blank", "144-chars", "143-chars-once-stripped"],
)
async def test_bootstrap_operator_must_be_1_to_143_characters(
    operator: str, *, accepted: bool
) -> None:
    """``system:bootstrap:<operator>`` must fit the 160-character audit actor column.

    Mutant killed: ``bootstrap_admin`` without its operator bound, so a too-long operator
    reaches the store, which fails with a DataError and answers 503.
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    request = replace(bootstrap_request(), operator=operator)
    before = store_state(world.store)

    if accepted:
        await world.admin.bootstrap_admin(request, deliver=deliver_nowhere)
        (entry,) = world.store.audit
        assert entry.actor == f"system:bootstrap:{operator.strip()}"
        assert len(entry.actor) == 160
        return
    with pytest.raises(HarborValidationError) as raised:
        await world.admin.bootstrap_admin(request, deliver=deliver_nowhere)

    assert raised.value.details == {"field": "operator"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "refused_days", "cap_days"),
    [("dev", 8, 7), ("staging", 91, 90), ("prod", 91, 90)],
    ids=["dev-8d", "staging-91d", "prod-91d"],
)
async def test_key_lifetime_capped_per_environment(
    environment: str, refused_days: int, cap_days: int
) -> None:
    """Keys live at most 7, 30 or 90 days, by environment.

    Mutant killed: ``issue_key`` without its lifetime check.
    """
    world = corpus_world(environment)
    actor = await world.actor("acl.admin")
    owner = Caller(CallerKind.USER, world.store.user_id("nogroup.user"), TENANT)
    before = store_state(world.store)

    with pytest.raises(HarborValidationError) as raised:
        await world.admin.issue_key(
            actor, owner=owner, name="too-long", lifetime=timedelta(days=refused_days)
        )

    assert raised.value.details == {"field": "lifetime"}
    assert store_state(world.store) == before
    key = await world.admin.issue_key(
        actor, owner=owner, name="at-the-cap", lifetime=timedelta(days=cap_days)
    )
    assert key.expires_at == CANARY_ISSUED_AT + timedelta(days=cap_days)
    assert key.raw_key.startswith(f"hrk_{environment}_v1_{key.key_id}.")


@pytest.mark.asyncio
async def test_rotation_grace_above_seven_days_refused() -> None:
    """Mutant killed: ``rotate_key`` without its grace check."""
    world = corpus_world()
    actor = await world.actor("acl.admin")
    key_id = world.store.key_id("hr.user")
    before = store_state(world.store)

    with pytest.raises(HarborValidationError) as raised:
        await world.admin.rotate_key(
            actor, key_id=key_id, grace=timedelta(days=7, seconds=1), lifetime=timedelta(days=1)
        )

    assert raised.value.details == {"field": "grace"}
    assert store_state(world.store) == before
    rotated = await world.admin.rotate_key(
        actor, key_id=key_id, grace=timedelta(days=7), lifetime=timedelta(days=1)
    )
    assert rotated.name == "hr.user"


@pytest.mark.asyncio
async def test_rotate_key_keeps_the_legacy_owner() -> None:
    """A moved key's replacement still acts for its old owner, so its conversations stay.

    Mutant killed: ``rotate_key`` builds the new key without the old key's
    ``legacy_owner``, so the rotated key acts as ``group:<id>``.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    owner = Caller(CallerKind.SERVICE, world.store.group_id("Workflow-Service"), TENANT)
    generated = generate_key("dev")
    moved = KeyIssue(
        ApiKeyId(generated.key_id),
        owner,
        "user-alex-laptop",
        "dev",
        CANARY_ISSUED_AT + timedelta(days=30),
        generated.secret_hash,
        legacy_owner="user-alex",
    )
    await world.store.apply(moved, actor=AuditActor.system("migration"), at=CANARY_ISSUED_AT)

    rotated = await world.admin.rotate_key(
        actor, key_id=moved.key_id, grace=timedelta(0), lifetime=timedelta(days=1)
    )

    found = await world.store.find_key(TENANT, rotated.key_id)
    assert found is not None
    assert found.legacy_owner == "user-alex"


@pytest.mark.asyncio
async def test_revoke_key_forgets_cached_context() -> None:
    """A revoked key is refused at once in the process that revoked it.

    Mutant killed: ``revoke_key`` does not call ``forget_key``.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    await world.actor("hr.user")

    assert await world.admin.revoke_key(
        actor, key_id=world.store.key_id("hr.user"), reason="left the company"
    )

    with pytest.raises(HarborAuthError) as raised:
        await world.actor("hr.user")
    assert raised.value.forbidden is False


@pytest.mark.asyncio
async def test_revoke_key_twice_returns_false_and_forgets_each_time() -> None:
    """Revoking a key twice answers False the second time and drops its cache both times.

    A key revoked by the CLI or another replica may still be cached here, so the cache
    is dropped even when this revocation changed nothing.

    Mutants killed: ``forget_key`` called only when the revocation was applied, which
    keeps that cached context for up to the TTL; and a second ``key.revoked`` audit row.
    """
    store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    forgotten: list[ApiKeyId] = []
    admin = AccessAdminService(
        store,
        store,
        AccessAdminOptions(environment="dev"),
        forget_key=forgotten.append,
        clock=FakeClock().wall,
    )
    actor = await loaded_access(store, "acl.admin")
    key_id = store.key_id("hr.user")

    assert await admin.revoke_key(actor, key_id=key_id, reason="left the company") is True
    assert await admin.revoke_key(actor, key_id=key_id, reason="left the company") is False

    assert forgotten == [key_id, key_id]
    assert [e.action for e in store.audit].count(AuditAction.KEY_REVOKED) == 1


class _DelegatingReader:
    """The store seen only as a ``PermissionReader``."""

    def __init__(self, store: InMemoryAccessStore) -> None:
        self._store = store

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        return await self._store.load_key(key_id)

    async def caller_grants(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        return await self._store.caller_grants(caller)

    async def locate(self, tenant_id: TenantId, narrowing: Narrowing) -> LocatedResources:
        return await self._store.locate(tenant_id, narrowing)

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        return await self._store.document_facts(document_ids)


class _UnavailableGrantsReader(_DelegatingReader):
    """A reader that cannot read anyone's grants."""

    async def caller_grants(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        raise HarborAuthorizationUnavailableError("permission store unavailable")


class _GatedReader(_DelegatingReader):
    """A reader whose ``load_key`` reads the key, then waits at a gate before returning it."""

    def __init__(self, store: InMemoryAccessStore) -> None:
        super().__init__(store)
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        loaded = await super().load_key(key_id)
        self.entered.set()
        await self.gate.wait()
        return loaded


@pytest.mark.asyncio
async def test_revoke_during_an_inflight_load_keeps_the_old_context_out_of_the_cache() -> None:
    """A load in flight while an admin revokes the key is answered, and the next call refused.

    Mutant killed: the old context cached by the load that was in flight, which keeps the
    revoked key working for one TTL.
    """
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    clock = FakeClock()
    gated = _GatedReader(store)
    access = AccessService(
        gated, AccessServiceOptions(environment="dev"), clock=clock.wall, monotonic=clock.monotonic
    )
    admin = AccessAdminService(
        store,
        store,
        AccessAdminOptions(environment="dev"),
        forget_key=access.forget_key,
        clock=clock.wall,
    )
    actor = await loaded_access(store, "acl.admin")
    loads = store.calls["load_key"]
    load = asyncio.create_task(access.context_for_key(raw_keys["hr.user"]))
    await gated.entered.wait()

    assert await admin.revoke_key(actor, key_id=store.key_id("hr.user"), reason="laptop lost")
    gated.gate.set()
    await load

    with pytest.raises(HarborAuthError):
        await access.context_for_key(raw_keys["hr.user"])
    assert store.calls["load_key"] == loads + 2


def test_admin_options_reject_unknown_environment() -> None:
    """Mutant killed: ``AccessAdminOptions`` without its environment check."""
    with pytest.raises(ValueError, match="environment"):
        AccessAdminOptions(environment="production")


@pytest.mark.asyncio
async def test_list_grants_hides_grants_outside_the_actors_admin_reach() -> None:
    """A project-A admin pages through project A's grants only, one full page at a time.

    With one grant per page, the store's single-row pages hold uncovered grants between
    covered ones, so each page must keep reading the store until it is full.

    Mutant killed: the coverage filter in ``list_grants`` removed, so tenant-wide and
    internal-engineering grants are listed too.
    """
    world = corpus_world()
    actor = await project_a_admin(world)
    every = await world.store.list_grants(TENANT, group_id=None, limit=100, after=None)
    expected = [g for g in every.items if g.target.project_id == canary_project_id(PROJECT_A)]
    assert len(expected) < len(every.items)

    listed: list[Grant] = []
    cursor: str | None = None
    while True:
        page = await world.admin.list_grants(actor, group_id=None, limit=1, cursor=cursor)
        listed.extend(page.items)
        if page.next_cursor is None:
            break
        assert len(page.items) == 1
        cursor = page.next_cursor

    assert listed == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(LISTINGS))
async def test_list_methods_refused_for_reader(method: str) -> None:
    """A reader of the tenant gets 403 from every admin listing.

    Mutant killed: the admin check of that listing removed.
    """
    world = corpus_world()
    actor = await world.actor("eng.user")

    with pytest.raises(HarborAuthError) as raised:
        await LISTINGS[method](world, actor)

    assert raised.value.forbidden is True


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(LISTINGS))
async def test_list_methods_answer_the_tenant_admin(method: str) -> None:
    """Every listing method answers an admin of the tenant."""
    world = corpus_world()
    actor = await world.actor("acl.admin")

    page = await LISTINGS[method](world, actor)

    assert page.items


@pytest.mark.asyncio
async def test_list_users_walks_only_the_actors_tenant_by_cursor() -> None:
    """Listing users by cursor walks only the actor's own tenant.

    Mutant killed: the store's user listing without its tenant condition, so the tenant B
    user is listed.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")

    seen: list[str] = []
    cursor: str | None = None
    while True:
        page = await world.admin.list_users(actor, limit=2, cursor=cursor)
        seen.extend(user.user_id for user in page.items)
        assert all(user.tenant_id == TENANT for user in page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    tenant_b_user = world.store.user_id("tenantb.user")
    assert seen == sorted(seen)
    assert len(seen) == 4
    assert tenant_b_user not in seen


_HEX32 = "0" * 32
_BAD_PAGES: dict[str, tuple[str, Callable[[AdminWorld, CallerAccess], Awaitable[object]]]] = {
    "limit-0": ("limit", lambda w, a: w.admin.list_users(a, limit=0, cursor=None)),
    "limit-101": ("limit", lambda w, a: w.admin.list_groups(a, limit=101, cursor=None)),
    "users-group-cursor": (
        "cursor",
        lambda w, a: w.admin.list_users(a, limit=10, cursor=f"grp_{_HEX32}"),
    ),
    "groups-user-cursor": (
        "cursor",
        lambda w, a: w.admin.list_groups(a, limit=10, cursor=f"usr_{_HEX32}"),
    ),
    "members-grant-cursor": (
        "cursor",
        lambda w, a: w.admin.list_members(
            a, group_id=w.store.group_id("HR"), limit=10, cursor=f"gnt_{_HEX32}"
        ),
    ),
    "grants-short-cursor": (
        "cursor",
        lambda w, a: w.admin.list_grants(a, group_id=None, limit=10, cursor="gnt_0"),
    ),
    "keys-user-cursor": (
        "cursor",
        lambda w, a: w.admin.list_keys(a, limit=10, cursor=f"usr_{_HEX32}"),
    ),
    "keys-upper-hex-cursor": (
        "cursor",
        lambda w, a: w.admin.list_keys(a, limit=10, cursor="A" * 24),
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_BAD_PAGES))
async def test_bad_cursor_and_limit_are_validation_errors(case: str) -> None:
    """A malformed cursor or limit is a validation error that names the field."""
    world = corpus_world()
    actor = await world.actor("acl.admin")
    field, call = _BAD_PAGES[case]

    with pytest.raises(HarborValidationError) as raised:
        await call(world, actor)

    assert type(raised.value) is HarborValidationError
    assert raised.value.details == {"field": field}


@pytest.mark.asyncio
async def test_add_member_unknown_group_is_not_found_unknown_user_is_unknown_reference() -> None:
    """The group is a path ID (404, the same for unknown and foreign); the user is a body field.

    Mutants killed: both mapped the same way (``add_member`` without its ``group_id``
    mapping, or with ``user_id`` mapped too), and the unknown-reference 404 raised without
    ``from None``.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    nogroup = world.store.user_id("nogroup.user")
    before = store_state(world.store)

    errors: list[BaseException] = []
    for group_id in (new_group_id(), world.store.group_id("B-Staff")):
        with pytest.raises(HarborNotFoundError) as not_found:
            await world.admin.add_member(actor, group_id=group_id, user_id=nogroup)
        errors.append(not_found.value)
    with pytest.raises(UnknownReferenceError) as unknown_user:
        await world.admin.add_member(
            actor, group_id=world.store.group_id("HR"), user_id=new_user_id()
        )

    for error in errors:
        assert_identical_not_found(error)
    assert unknown_user.value.details == {"field": "user_id"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("group_name", [None, "Platform-Admins"], ids=["default", "custom"])
async def test_bootstrap_admin_custom_group_name(group_name: str | None) -> None:
    """The bootstrap admin group is named by the request, defaulting to ``tenant-admins``."""
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    expected_name = group_name or DEFAULT_ADMIN_GROUP

    first = await bootstrap(world, group_name=expected_name)

    actor = await world.access.context_for_key(first.key.raw_key)
    groups = await world.admin.list_groups(actor, limit=10, cursor=None)
    assert groups.items == (GroupRecord(first.group_id, TENANT, expected_name),)
    assert DEFAULT_ADMIN_GROUP == "tenant-admins"
    (entry,) = world.store.audit
    assert entry.action is AuditAction.TENANT_BOOTSTRAPPED
    assert entry.actor == f"system:bootstrap:{BOOTSTRAP_OPERATOR}"
    assert entry.actor_key_id is None
    assert first.key.owner == Caller(CallerKind.USER, first.user_id, TENANT)


@pytest.mark.asyncio
async def test_bootstrap_failed_delivery_writes_nothing() -> None:
    """A delivery that raises leaves no rows and no audit entry, and its error is not replaced.

    Mutant killed: ``bootstrap_admin`` applies the change before it delivers the key.
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    failure = OSError("disk full")
    before = store_state(world.store)

    async def refuse(issued: IssuedKey) -> None:
        raise failure

    with pytest.raises(OSError) as raised:
        await world.admin.bootstrap_admin(bootstrap_request(), deliver=refuse)

    assert raised.value is failure
    assert store_state(world.store) == before
    await bootstrap(world)


@pytest.mark.asyncio
async def test_bootstrap_delivers_before_commit() -> None:
    """The key is delivered while the tenant still has no admin, and is the key returned.

    Mutant killed: ``bootstrap_admin`` delivers the key after it applies the change.
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    seen: list[tuple[IssuedKey, int, int]] = []

    async def observe(issued: IssuedKey) -> None:
        users = await world.store.list_users(TENANT, limit=100, after=None)
        seen.append((issued, len(users.items), len(world.store.audit)))

    result = await world.admin.bootstrap_admin(bootstrap_request(), deliver=observe)

    assert seen == [(result.key, 0, 0)]
    assert len(world.store.audit) == 1


@pytest.mark.asyncio
async def test_bootstrap_apply_failure_after_delivery_propagates() -> None:
    """A commit refused after delivery raises its own error; the delivery is not undone.

    Mutant killed: ``bootstrap_admin`` swallowing the store's refusal, so the CLI reports
    a key that was never committed as created.
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    await bootstrap(world)
    delivered: list[IssuedKey] = []

    async def keep(issued: IssuedKey) -> None:
        delivered.append(issued)

    with pytest.raises(HarborAlreadyExistsError):
        await world.admin.bootstrap_admin(
            replace(bootstrap_request(), email="second.admin@example.com"), deliver=keep
        )

    assert len(delivered) == 1
    assert len(world.store.audit) == 1


@pytest.mark.asyncio
async def test_issue_key_for_owner_of_another_tenant_is_unknown_reference() -> None:
    """A key is only issued to an owner of the actor's tenant.

    Mutant killed: ``issue_key`` passes the owner's own tenant to the store, which then
    issues a key to a tenant-B user.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    foreign = Caller(CallerKind.USER, world.store.user_id("tenantb.user"), TenantId(TENANT_B))
    before = store_state(world.store)

    with pytest.raises(UnknownReferenceError) as raised:
        await world.admin.issue_key(
            actor, owner=foreign, name="cross-tenant", lifetime=timedelta(days=1)
        )

    assert raised.value.details == {"field": "owner"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_revoke_all_tenants_grant_needs_an_all_tenants_admin() -> None:
    """A tenant admin cannot revoke an ALL grant it cannot list; an ALL admin can.

    Two checks refuse it: the ALL target in ``_manage_outcome``, and the group check, since
    the grant's group holds an ALL grant. Removing either alone changes nothing.

    Mutant killed: an ALL target authorized as its tenant together with ``revoke_grant``
    without its group check, so the tenant admin revokes it.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    all_grant = Grant(
        new_grant_id(),
        world.store.group_id("HR"),
        ResourceRef(TENANT, all_tenants=True),
        GrantRole.READER,
    )
    world.store.seed_grant(all_grant)
    before = store_state(world.store)

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.revoke_grant(actor, grant_id=all_grant.grant_id)

    assert_identical_not_found(raised.value)
    assert store_state(world.store) == before
    world.store.seed_grant(
        Grant(
            new_grant_id(),
            world.store.group_id("ACL-Admins"),
            ResourceRef(TENANT, all_tenants=True),
            GrantRole.ADMIN,
        )
    )
    await world.admin.revoke_grant(actor, grant_id=all_grant.grant_id)
    assert await world.store.find_grant(TENANT, all_grant.grant_id) is None


_EXPLAIN_NOT_FOUND = ["unknown_user", "foreign_user", "unknown_document", "foreign_document"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _EXPLAIN_NOT_FOUND)
async def test_explain_unknown_or_foreign_user_or_document_is_identical_not_found(
    case: str,
) -> None:
    """Unknown and foreign users and documents all give the same 404.

    Mutants killed: ``explain`` without the tenant check on the document's labels, and
    ``explain`` without the ``has_user`` check.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    user_id = world.store.user_id("hr.user")
    document_id = world.store.document("cpm", CANARY_DOCUMENT_NAME).document_id
    if case == "unknown_user":
        user_id = new_user_id()
    elif case == "foreign_user":
        user_id = world.store.user_id("tenantb.user")
    elif case == "unknown_document":
        document_id = DocumentId("doc_unknown")
    else:
        document_id = world.store.document("tenantb", CANARY_DOCUMENT_NAME).document_id

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.explain(actor, user_id=user_id, document_id=document_id)

    assert type(raised.value) is HarborNotFoundError
    assert str(raised.value) == NOT_FOUND


class _NoActiveVersionReader(_DelegatingReader):
    """A reader whose documents have no ACTIVE version."""

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        facts = await super().document_facts(document_ids)
        return {key: replace(value, active_version_id=None) for key, value in facts.items()}


@pytest.mark.asyncio
async def test_explain_document_without_active_version_is_not_active() -> None:
    """Explaining a document with no active version reports it as not active."""
    store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    admin = AccessAdminService(
        _NoActiveVersionReader(store),
        store,
        AccessAdminOptions(environment="dev"),
        forget_key=lambda key_id: None,
        clock=FakeClock().wall,
    )
    actor = await loaded_access(store, "acl.admin")

    explanation = await admin.explain(
        actor,
        user_id=store.user_id("hr.user"),
        document_id=store.document("cpm", CANARY_DOCUMENT_NAME).document_id,
    )

    assert explanation.allowed is False
    assert explanation.grant_id is None
    assert explanation.reason is DenyReason.NOT_ACTIVE
    assert explanation.labels.source_id == str(CPM)


@pytest.mark.asyncio
async def test_store_unavailable_refuses_without_fallback() -> None:
    """An unreadable permission store refuses the change; nothing falls back to wider access.

    Only the reader fails, so a fallback would reach the working admin store and write.

    Mutant killed: ``_fresh_grants`` falls back to the cached ``actor.grants`` when the
    reader is unavailable.
    """
    store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    admin = AccessAdminService(
        _UnavailableGrantsReader(store),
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
    assert store.calls["apply"] == 0


@pytest.mark.asyncio
async def test_remove_member_and_delete_group_unknown_path_ids_are_identical_not_found() -> None:
    """Unknown and foreign path IDs give one 404 with no store error chained to it.

    Mutant killed: the store's not-found error re-raised without ``from None``, so it shows
    as the 404's context.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    hr = world.store.group_id("HR")
    foreign = world.store.group_id("B-Staff")
    before = store_state(world.store)

    foreign_key = world.store.key_id("tenantb.user")
    calls: list[Callable[[], Awaitable[object]]] = [
        lambda: world.admin.remove_member(
            actor, group_id=hr, user_id=world.store.user_id("eng.user")
        ),
        lambda: world.admin.remove_member(
            actor, group_id=foreign, user_id=world.store.user_id("tenantb.user")
        ),
        lambda: world.admin.delete_group(actor, group_id=foreign),
        lambda: world.admin.delete_group(actor, group_id=new_group_id()),
        lambda: world.admin.revoke_key(actor, key_id=foreign_key, reason="left"),
        lambda: world.admin.rotate_key(
            actor, key_id=foreign_key, grace=timedelta(0), lifetime=timedelta(days=1)
        ),
        lambda: world.admin.list_members(actor, group_id=foreign, limit=10, cursor=None),
    ]
    for call in calls:
        with pytest.raises(HarborNotFoundError) as raised:
            await call()
        assert_identical_not_found(raised.value)

    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_create_group_strips_the_name_and_refuses_a_blank_one() -> None:
    """A group name is stored stripped and a blank one is refused."""
    world = corpus_world()
    actor = await world.actor("acl.admin")

    group_id = await world.admin.create_group(actor, name="  Contractors ")
    with pytest.raises(HarborValidationError) as raised:
        await world.admin.create_group(actor, name="   ")

    assert raised.value.details == {"field": "name"}
    groups = await world.store.list_groups(TENANT, limit=100, after=None)
    assert GroupRecord(group_id, TENANT, "Contractors") in groups.items


@pytest.mark.asyncio
async def test_issue_key_name_must_match_the_key_name_pattern() -> None:
    """A key name outside the key name pattern is refused."""
    world = corpus_world()
    actor = await world.actor("acl.admin")
    owner = Caller(CallerKind.USER, world.store.user_id("nogroup.user"), TENANT)
    before = store_state(world.store)

    with pytest.raises(HarborValidationError) as raised:
        await world.admin.issue_key(
            actor, owner=owner, name="Laptop Key", lifetime=timedelta(days=1)
        )

    assert raised.value.details == {"field": "name"}
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_grant_is_stored_and_audited_with_the_actor_and_its_key() -> None:
    """A grant is stored and audited with the actor and the key it was made with."""
    world = corpus_world()
    actor = await world.actor("acl.admin")

    grant_id = await world.admin.grant(
        actor,
        group_id=world.store.group_id("HR"),
        target=ResourceRef(TENANT, canary_project_id(PROJECT_INTERNAL)),
        role=GrantRole.ADMIN,
    )

    found = await world.store.find_grant(TENANT, grant_id)
    assert found == Grant(
        grant_id,
        world.store.group_id("HR"),
        ResourceRef(TENANT, canary_project_id(PROJECT_INTERNAL)),
        GrantRole.ADMIN,
    )
    entry = world.store.audit[-1]
    assert (entry.actor, entry.actor_key_id) == (
        actor.caller.principal_id,
        world.store.key_id("acl.admin"),
    )
