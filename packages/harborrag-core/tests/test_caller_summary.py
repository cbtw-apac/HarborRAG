"""``CallerSummary``: the one description of a key that HTTP and MCP both return."""

from __future__ import annotations

import random
from dataclasses import replace

import pytest

from harborrag_core.contracts.access import CallerSummary, GrantSummary
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    TENANT_A,
    canary_source_id,
)
from harborrag_core.security.grants import CallerAccess, CallerKind, GrantRole
from harborrag_core.testing.access_fakes import InMemoryAccessStore

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ME_CONTRACT_FIELDS = {
    "principal_id",
    "caller_kind",
    "user_id",
    "key_id",
    "tenant_id",
    "group_ids",
    "grants",
    "role",
    "legacy_owner",
}


async def _access(store: InMemoryAccessStore, name: str) -> CallerAccess:
    """Load a canary key the way the access service builds its context."""
    loaded = await store.load_key(store.key_id(name))
    assert loaded is not None
    return CallerAccess(
        caller=loaded.caller,
        key_id=loaded.key_id,
        group_ids=loaded.group_ids,
        grants=loaded.grants,
        key_expires_at=loaded.expires_at,
    )


@pytest.fixture
def world() -> tuple[InMemoryAccessStore, dict[str, str]]:
    """The canary corpus in an in-memory store, with each key's raw value."""
    store, keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, environment="dev")
    return store, dict(keys)


@pytest.mark.asyncio
async def test_caller_summary_hr_user_lists_both_groups_and_three_grants(
    world: tuple[InMemoryAccessStore, dict[str, str]],
) -> None:
    """Kills: a summary that keeps only the first group's grants."""
    store, _ = world

    summary = CallerSummary.from_access(await _access(store, "hr.user"))

    user_id = store.user_id("hr.user")
    assert summary.user_id == user_id
    assert summary.principal_id == f"user:{user_id}"
    assert summary.caller_kind is CallerKind.USER
    assert summary.key_id == store.key_id("hr.user")
    assert summary.tenant_id == TENANT_A == "CANARY-TENANT-A"
    assert summary.group_ids == tuple(sorted([store.group_id("HR"), store.group_id("Recruitment")]))
    assert {(g.group_id, g.source_id) for g in summary.grants} == {
        (store.group_id("HR"), canary_source_id("employees")),
        (store.group_id("HR"), canary_source_id("recruiting")),
        (store.group_id("Recruitment"), canary_source_id("recruiting")),
    }
    assert len(summary.grants) == 3
    assert all(
        g.role is GrantRole.READER
        and g.project_id == PROJECT_A
        and g.tenant_id == TENANT_A
        and not g.all_tenants
        for g in summary.grants
    )


@pytest.mark.asyncio
async def test_caller_summary_service_key_has_group_and_no_user(
    world: tuple[InMemoryAccessStore, dict[str, str]],
) -> None:
    """Kills: ``user_id = caller.id`` regardless of kind."""
    store, _ = world

    summary = CallerSummary.from_access(await _access(store, "workflow.service"))

    assert summary.user_id is None
    assert summary.caller_kind is CallerKind.SERVICE
    assert summary.principal_id == f"group:{store.group_id('Workflow-Service')}"
    assert summary.group_ids == (store.group_id("Workflow-Service"),)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key_name", "role"),
    [("acl.admin", GrantRole.ADMIN), ("hr.user", GrantRole.READER), ("nogroup.user", None)],
)
async def test_caller_summary_role_is_highest_grant_role(
    world: tuple[InMemoryAccessStore, dict[str, str]], key_name: str, role: GrantRole | None
) -> None:
    """Kills: the first grant's role, ``min`` instead of ``max``, a reader default with no grants."""
    store, _ = world

    summary = CallerSummary.from_access(await _access(store, key_name))

    assert summary.role is role
    if role is None:
        assert summary.grants == ()
        assert summary.group_ids == ()


@pytest.mark.asyncio
async def test_caller_summary_role_is_the_highest_of_mixed_roles(
    world: tuple[InMemoryAccessStore, dict[str, str]],
) -> None:
    """Kills: the first grant's role and ``min`` instead of ``max`` on a mixed set."""
    store, _ = world
    access = await _access(store, "hr.user")
    grants = (
        replace(access.grants[0], role=GrantRole.INGESTOR),
        replace(access.grants[1], role=GrantRole.READER),
        replace(access.grants[2], role=GrantRole.ADMIN),
    )

    for ordering in (grants, tuple(reversed(grants))):
        summary = CallerSummary.from_access(replace(access, grants=ordering))
        assert summary.role is GrantRole.ADMIN


@pytest.mark.asyncio
async def test_caller_summary_json_does_not_depend_on_grant_order(
    world: tuple[InMemoryAccessStore, dict[str, str]],
) -> None:
    """Kills: unsorted output, which would make the HTTP and MCP parity check flaky."""
    store, _ = world
    access = await _access(store, "hr.user")
    expected = CallerSummary.from_access(access).model_dump_json()

    for seed in range(5):
        grants = list(access.grants)
        random.Random(seed).shuffle(grants)
        shuffled = replace(access, grants=tuple(grants))
        assert CallerSummary.from_access(shuffled).model_dump_json() == expected
    assert [g.grant_id for g in CallerSummary.from_access(access).grants] == sorted(
        g.grant_id for g in access.grants
    )


def test_caller_summary_fields_are_exactly_the_me_contract() -> None:
    """Kills: an added email, name or hash field."""
    assert set(CallerSummary.model_fields) == ME_CONTRACT_FIELDS
    assert set(GrantSummary.model_fields) == {
        "grant_id",
        "group_id",
        "tenant_id",
        "project_id",
        "source_id",
        "all_tenants",
        "role",
    }
