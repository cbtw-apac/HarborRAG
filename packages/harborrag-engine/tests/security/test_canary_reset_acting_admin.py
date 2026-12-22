"""A canary tenant whose first admin is someone else, and the way back the refusal gives."""

from __future__ import annotations

from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborAlreadyExistsError,
)
from harborrag_core.security.access_admin import IssuedKey
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_engine.security import BootstrapRequest

from .test_canary_reset import TENANT_A_ID, _reset_world

pytestmark = [pytest.mark.unit, pytest.mark.acl]

FIRST_ADMIN = BootstrapRequest(
    tenant_id=TENANT_A_ID,
    email="first.admin@example.com",
    display_name="First Admin",
    operator="cli:alex",
    key_name="first-admin",
    lifetime=timedelta(days=7),
)


@pytest.mark.asyncio
async def test_a_tenant_first_bootstrapped_for_another_admin_is_reset_after_the_named_fix() -> None:
    """The refusal's advice works when the corpus admin was never a user of the tenant.

    Bootstrapping the tenant again is refused, so the message does not suggest it. A
    current admin creates the corpus admin and adds it to its own admin group, and the
    reset then runs. Mutant killed: the advice to add the corpus admin back to a group,
    which such a tenant has neither the user nor the group for.
    """
    world = _reset_world()
    delivered: list[IssuedKey] = []

    async def deliver(issued: IssuedKey) -> None:
        delivered.append(issued)

    created = await world.world.admin.bootstrap_admin(FIRST_ADMIN, deliver=deliver)
    with pytest.raises(CanaryResetRefusedError) as refused:
        await world.reset()
    with pytest.raises(HarborAlreadyExistsError):
        await world.world.admin.bootstrap_admin(FIRST_ADMIN, deliver=deliver)

    advice = str(refused.value)
    assert refused.value.reason is CanaryRefusal.NO_ACTING_ADMIN
    assert "create the corpus admin user if it is missing" in advice
    assert "bootstrap" not in advice and "@" not in advice

    [corpus_admin] = [admin for admin in CANARY_CORPUS.admins if admin.tenant_id == TENANT_A_ID]
    current = await world.world.access.context_for_key(delivered[0].raw_key)
    user_id = await world.world.admin.add_user(
        current, email=corpus_admin.email, display_name=corpus_admin.name
    )
    await world.world.admin.add_member(current, group_id=created.group_id, user_id=user_id)

    result = await world.reset()

    assert TENANT_A_ID in result.admin_keys
