"""A tenant's first admin and its recovery: tenant checks, ``reissue_admin_key`` and its audit."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

import pytest

from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthError,
    HarborNotFoundError,
    HarborValidationError,
)
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_admin import AuditAction, IssuedKey
from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_B
from harborrag_core.security.context import PLATFORM_TENANT_ID
from harborrag_core.security.grants import Caller, CallerKind
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security.access_admin_inputs import TENANT_ID_MESSAGE

from .admin_world import (
    BOOTSTRAP_EMAIL,
    BOOTSTRAP_OPERATOR,
    TENANT,
    AdminWorld,
    assert_identical_not_found,
    bootstrap,
    bootstrap_request,
    build_world,
    corpus_world,
    deliver_nowhere,
    project_a_admin,
    store_state,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

DAY_SECONDS = 24 * 60 * 60
TENANT_ID_LIMIT = 128


class _Deliveries:
    """Records each key handed to ``deliver``, as a CLI that writes a file would get it."""

    def __init__(self) -> None:
        self.keys: list[IssuedKey] = []

    async def __call__(self, issued: IssuedKey) -> None:
        """Keep the key."""
        self.keys.append(issued)


def _fresh_world() -> AdminWorld:
    return build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))


Entry = Callable[[AdminWorld, TenantId, _Deliveries], Awaitable[object]]

ENTRIES: dict[str, Entry] = {
    "bootstrap": lambda world, tenant, deliver: world.admin.bootstrap_admin(
        replace(bootstrap_request(), tenant_id=tenant), deliver=deliver
    ),
    "reissue": lambda world, tenant, deliver: world.admin.reissue_admin_key(
        replace(bootstrap_request(), tenant_id=tenant), deliver=deliver
    ),
}
"""Both ways an operator reaches a tenant without an actor."""


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", list(ENTRIES))
@pytest.mark.parametrize(
    ("tenant_id", "message"),
    [
        pytest.param("", "tenant_id must not be empty", id="blank"),
        pytest.param(" CANARY-TENANT-A", TENANT_ID_CHARACTER_MESSAGE, id="leading-space"),
        pytest.param("CANARY-TENANT-A ", TENANT_ID_CHARACTER_MESSAGE, id="trailing-space"),
        pytest.param("CANARY TENANT-A", TENANT_ID_CHARACTER_MESSAGE, id="inner-space"),
        pytest.param("*", "tenant_id must name one tenant, not *", id="all-tenants"),
        pytest.param(
            "T" * (TENANT_ID_LIMIT + 1), "tenant_id must be at most 128 characters", id="129-chars"
        ),
        pytest.param("CANARY-TENANT-A\x00", TENANT_ID_CHARACTER_MESSAGE, id="nul"),
        pytest.param("CANARY\x7fTENANT-A", TENANT_ID_CHARACTER_MESSAGE, id="delete"),
        pytest.param("CANARY-TENANT-A\u200b", TENANT_ID_CHARACTER_MESSAGE, id="zero-width-space"),
        pytest.param("\ufeffCANARY-TENANT-A", TENANT_ID_CHARACTER_MESSAGE, id="byte-order-mark"),
        pytest.param("CANARY\u00adTENANT-A", TENANT_ID_CHARACTER_MESSAGE, id="soft-hyphen"),
        pytest.param("CANARY-TENANT-A\ud800", TENANT_ID_CHARACTER_MESSAGE, id="lone-surrogate"),
        pytest.param(PLATFORM_TENANT_ID, TENANT_ID_MESSAGE, id="platform"),
        pytest.param("Z\u00fcrich", TENANT_ID_MESSAGE, id="non-ascii"),
    ],
)
async def test_operator_entry_refuses_a_malformed_tenant_before_delivery(
    entry: str, tenant_id: str, message: str
) -> None:
    """Both entry points reject invisible characters consistently and enforce namespace rules.

    Validation precedes key delivery, writes and the lookup of an admin for reissue.

    Mutants killed, per case:

    - blank and inner-space: the tenant check removed, so the store creates the tenant;
    - leading-space and trailing-space: the tenant stripped instead of refused, which
      bootstraps a second admin of ``CANARY-TENANT-A``;
    - all-tenants: the ``*`` comparison removed;
    - 129-chars: the length bound removed, which PostgreSQL refuses only after delivery;
    - nul and delete: control characters let through, since only whitespace was refused,
      so PostgreSQL refuses a NUL only after delivery;
    - zero-width-space, byte-order-mark and soft-hyphen: format characters let through,
      which bootstraps a second tenant that prints as ``CANARY-TENANT-A``;
    - lone-surrogate: a surrogate let through, which no store can encode;
    - platform and non-ascii: the namespace rule removed, so a tenant is created that no
      vector collection, graph or object prefix can be named after.

    The other cases answer the core rule's text, so an admin text of its own fails too.

    For ``reissue`` the check removed answers 404 instead of 422.
    """
    world = _fresh_world()
    await bootstrap(world)
    deliveries = _Deliveries()
    before = store_state(world.store)

    with pytest.raises(HarborValidationError) as raised:
        await ENTRIES[entry](world, TenantId(tenant_id), deliveries)

    assert raised.value.details == {"field": "tenant_id"}
    assert str(raised.value) == message
    assert "CANARY" not in message
    assert deliveries.keys == []
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_bootstrap_accepts_a_tenant_of_128_characters() -> None:
    """Mutant killed: the length bound off by one, refusing the longest valid tenant ID."""
    world = _fresh_world()
    tenant = TenantId("T" * TENANT_ID_LIMIT)

    result = await world.admin.bootstrap_admin(
        replace(bootstrap_request(), tenant_id=tenant), deliver=deliver_nowhere
    )

    assert result.key.owner.tenant_id == tenant


@pytest.mark.asyncio
async def test_reissue_recovers_a_tenant_whose_admin_keys_all_expired() -> None:
    """After every admin key expired, ``--reissue`` gives the same admin a working key.

    A second bootstrap stays refused. The email is matched in any case.

    Mutants killed: the key issued to anyone but the user found by email; and the email
    looked up as typed instead of normalized.
    """
    world = _fresh_world()
    first = await bootstrap(world)
    world.clock.advance(8 * DAY_SECONDS)
    with pytest.raises(HarborAuthError):
        await world.access.context_for_key(first.key.raw_key)
    with pytest.raises(HarborAlreadyExistsError):
        await world.admin.bootstrap_admin(
            replace(bootstrap_request(), email="second.admin@example.com"),
            deliver=deliver_nowhere,
        )
    deliveries = _Deliveries()

    issued = await world.admin.reissue_admin_key(
        replace(bootstrap_request(), email=BOOTSTRAP_EMAIL.upper(), key_name="recovered"),
        deliver=deliveries,
    )

    assert deliveries.keys == [issued]
    assert issued.owner == Caller(CallerKind.USER, first.user_id, TENANT)
    assert issued.name == "recovered"
    actor = await world.access.context_for_key(issued.raw_key)
    users = await world.admin.list_users(actor, limit=10, cursor=None)
    assert [user.user_id for user in users.items] == [first.user_id]


@pytest.mark.asyncio
async def test_reissue_writes_one_key_issued_row_as_the_bootstrap_operator() -> None:
    """The recovery is audited once, as ``key.issued`` by ``system:bootstrap:<operator>``.

    Mutants killed: the change audited as the admin user instead of the operator; and the
    operator's row carrying the new key's ID as the actor's key.
    """
    world = _fresh_world()
    first = await bootstrap(world)

    issued = await world.admin.reissue_admin_key(
        replace(bootstrap_request(), key_name="recovered"), deliver=deliver_nowhere
    )

    bootstrapped, reissued = world.store.audit
    assert bootstrapped.action is AuditAction.TENANT_BOOTSTRAPPED
    assert reissued.action is AuditAction.KEY_ISSUED
    assert reissued.actor == f"system:bootstrap:{BOOTSTRAP_OPERATOR}"
    assert reissued.actor_key_id is None
    assert (reissued.target_kind, reissued.target_id) == ("key", issued.key_id)
    assert dict(reissued.details) == {"owner": f"user:{first.user_id}"}


@pytest.mark.asyncio
async def test_reissue_delivers_before_commit_and_a_failed_delivery_writes_nothing() -> None:
    """Mutant killed: ``reissue_admin_key`` applies the key before it delivers it."""
    world = _fresh_world()
    await bootstrap(world)
    failure = OSError("disk full")
    before = store_state(world.store)

    async def refuse(issued: IssuedKey) -> None:
        raise failure

    with pytest.raises(OSError) as raised:
        await world.admin.reissue_admin_key(bootstrap_request(), deliver=refuse)

    assert raised.value is failure
    assert store_state(world.store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["reader", "project-admin"])
async def test_reissue_refused_for_a_user_without_a_tenant_admin_grant(holder: str) -> None:
    """Only a member of a group with an admin grant on the whole tenant gets a key.

    Mutants killed: the admin check removed (both cases); any admin grant accepted
    whatever its target, so a project A admin gets a recovery key (project-admin); and a
    403 instead of the one 404, which tells the operator the email exists (both cases).
    """
    world = corpus_world()
    if holder == "project-admin":
        await project_a_admin(world)
    email = {"reader": "hr.user@example.com", "project-admin": "nogroup.user@example.com"}[holder]
    deliveries = _Deliveries()
    before = store_state(world.store)

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.reissue_admin_key(
            replace(bootstrap_request(), email=email), deliver=deliveries
        )

    assert_identical_not_found(raised.value)
    assert deliveries.keys == []
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_reissue_refused_for_an_unknown_email() -> None:
    """Mutant killed: the missing-user check removed, so an unknown email is not the 404."""
    world = corpus_world()
    deliveries = _Deliveries()
    before = store_state(world.store)

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.reissue_admin_key(
            replace(bootstrap_request(), email="nobody@example.com"), deliver=deliveries
        )

    assert_identical_not_found(raised.value)
    assert deliveries.keys == []
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_reissue_refused_for_another_tenants_admin() -> None:
    """The admin of tenant B gets no key when the operator names the canary tenant.

    The email lookup and the grant read are each scoped to the named tenant, so removing
    either alone still refuses; the lookup's scope alone is pinned by the store contract.
    Mutant killed: the email lookup ignoring the tenant together with the admin check and
    the key using the found user's own tenant.
    """
    world = corpus_world()
    await world.admin.bootstrap_admin(
        replace(bootstrap_request(), tenant_id=TenantId(TENANT_B), email="b.admin@example.com"),
        deliver=deliver_nowhere,
    )
    deliveries = _Deliveries()
    before = store_state(world.store)

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.reissue_admin_key(
            replace(bootstrap_request(), email="b.admin@example.com"), deliver=deliveries
        )

    assert_identical_not_found(raised.value)
    assert deliveries.keys == []
    assert store_state(world.store) == before
