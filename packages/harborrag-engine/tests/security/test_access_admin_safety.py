"""Admin changes that must stay safe at the edges: key bounds, unusable text and lost answers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborValidationError,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_admin import AccessChange, AuditActor, IssuedKey
from harborrag_core.security.canary_corpus import CANARY_CORPUS, CANARY_ISSUED_AT
from harborrag_core.security.grants import Caller, CallerAccess, CallerKind
from harborrag_core.testing.access_fakes import InMemoryAccessStore

from .admin_world import (
    TENANT,
    AdminWorld,
    bootstrap_request,
    build_world,
    corpus_world,
    deliver_nowhere,
    store_state,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

HOUR = timedelta(hours=1)


def _owner(world: AdminWorld) -> Caller:
    return Caller(CallerKind.USER, world.store.user_id("nogroup.user"), TENANT)


async def test_a_key_lives_at_least_one_hour() -> None:
    """Issuing and rotating refuse 59 minutes and accept 60.

    Kills the mutants: the shortest lifetime removed, lowered, or compared with ``<``.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    before = store_state(world.store)
    too_short = HOUR - timedelta(minutes=1)

    with pytest.raises(HarborValidationError) as issuing:
        await world.admin.issue_key(actor, owner=_owner(world), name="short", lifetime=too_short)
    with pytest.raises(HarborValidationError) as rotating:
        await world.admin.rotate_key(
            actor,
            key_id=world.store.key_id("hr.user"),
            grace=timedelta(0),
            lifetime=too_short,
        )

    assert issuing.value.details == rotating.value.details == {"field": "lifetime"}
    assert store_state(world.store) == before
    key = await world.admin.issue_key(actor, owner=_owner(world), name="hour", lifetime=HOUR)
    assert key.expires_at == CANARY_ISSUED_AT + HOUR


async def test_adding_a_member_returns_the_memberships_id() -> None:
    """The ID is the one the audit row and a duplicate's error name.

    Kills the mutant: no ID returned, or the two parts in another order.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    group_id, user_id = world.store.group_id("HR"), world.store.user_id("nogroup.user")

    membership_id = await world.admin.add_member(actor, group_id=group_id, user_id=user_id)

    assert membership_id == f"{group_id}:{user_id}"
    assert world.store.audit[-1].target_id == membership_id


Change = Callable[[AdminWorld, CallerAccess, str], Awaitable[object]]

TEXT_FIELDS: dict[str, Change] = {
    "email": lambda w, a, text: w.admin.add_user(
        a, email=f"new{text}@example.com", display_name="New"
    ),
    "display_name": lambda w, a, text: w.admin.add_user(
        a, email="new@example.com", display_name=f"New{text}Hire"
    ),
    "name": lambda w, a, text: w.admin.create_group(a, name=f"Night{text}Shift"),
    "reason": lambda w, a, text: w.admin.revoke_key(
        a, key_id=w.store.key_id("hr.user"), reason=f"lost{text}laptop"
    ),
    "operator": lambda w, a, text: w.admin.bootstrap_admin(
        replace(bootstrap_request(), operator=f"ops{text}@host"), deliver=deliver_nowhere
    ),
    "group_name": lambda w, a, text: w.admin.bootstrap_admin(
        replace(bootstrap_request(), group_name=f"tenant{text}admins"), deliver=deliver_nowhere
    ),
}
"""A change per text argument, each putting the given text inside an otherwise valid value."""


@pytest.mark.parametrize("field", list(TEXT_FIELDS))
@pytest.mark.parametrize("text", ["\x00", "\ud800"], ids=["nul", "lone-surrogate"])
async def test_text_a_database_cannot_store_is_a_validation_error(field: str, text: str) -> None:
    """PostgreSQL refuses both characters as an outage whose error can quote the value.

    Kills the mutant: the check left out for a field, so the caller sees 503 and the
    driver's error, which names the person, reaches the logs.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    before = store_state(world.store)

    with pytest.raises(HarborValidationError) as raised:
        await TEXT_FIELDS[field](world, actor, text)

    assert raised.value.details == {"field": field}
    assert "New" not in str(raised.value)
    assert store_state(world.store) == before


class _LostAnswerStore(InMemoryAccessStore):
    """A store that commits each change, then loses the connection before it can say so."""

    lose_answers = False

    async def apply(self, change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        applied = await super().apply(change, actor=actor, at=at)
        if self.lose_answers:
            raise HarborAuthorizationUnavailableError("connection lost after the commit")
        return applied


@pytest.mark.parametrize("ending", ["revoke", "rotate"])
async def test_a_lost_answer_still_drops_the_keys_cached_context(ending: str) -> None:
    """The key may be revoked or ended, so this process must stop trusting its cache.

    Kills the mutant: ``forget_key`` skipped when the store fails after the commit, which
    keeps a revoked key working here until its context expires.
    """
    store, raw_keys = _LostAnswerStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    world = build_world(store, raw_keys)
    actor = await world.actor("acl.admin")
    await world.actor("hr.user")
    key_id = store.key_id("hr.user")
    store.lose_answers = True
    world.clock.advance(1)

    with pytest.raises(HarborAuthorizationUnavailableError):
        if ending == "revoke":
            await world.admin.revoke_key(actor, key_id=key_id, reason="laptop lost")
        else:
            await world.admin.rotate_key(actor, key_id=key_id, grace=timedelta(0), lifetime=HOUR)

    with pytest.raises(HarborAuthError):
        await world.actor("hr.user")


@pytest.mark.parametrize("tenant_id", ["a:b", "a/b", "-a", "a\n", "\u0430cme"])
async def test_a_tenant_id_no_store_can_name_is_refused_before_delivery(tenant_id: str) -> None:
    """Qdrant, the graph and the object store name a tenant's data after its ID.

    Kills the mutant: the bootstrap's own looser rule, which commits a tenant and a key
    that no ingestion or search can ever use.
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    request = replace(bootstrap_request(), tenant_id=TenantId(tenant_id))
    delivered: list[IssuedKey] = []

    async def deliver(issued: IssuedKey) -> None:
        delivered.append(issued)

    with pytest.raises(HarborValidationError) as raised:
        await world.admin.bootstrap_admin(request, deliver=deliver)

    assert raised.value.details == {"field": "tenant_id"}
    assert delivered == []


async def test_a_key_name_that_starts_with_a_hyphen_is_refused_with_the_rule_it_breaks() -> None:
    """Kills the mutant: a message whose rule ``-ci`` already follows."""
    world = corpus_world()
    actor = await world.actor("acl.admin")

    with pytest.raises(HarborValidationError, match="starting with a letter or digit"):
        await world.admin.issue_key(actor, owner=_owner(world), name="-ci", lifetime=HOUR)

    assert await world.admin.issue_key(actor, owner=_owner(world), name="ci-1", lifetime=HOUR)
