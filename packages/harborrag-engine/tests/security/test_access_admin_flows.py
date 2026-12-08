"""Admin stories end to end over one in-memory store: wiring, revocation, explain and refusals."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthError,
    HarborInUseError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, GrantId, GroupId, UserId
from harborrag_core.security.access_admin import AuditAction
from harborrag_core.security.access_rules import (
    Action,
    ActionOutcome,
    CandidateRef,
    DenyReason,
    action_outcome,
)
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    CBTW,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import Caller, CallerAccess, CallerKind, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import AccessAdminService, AccessRequest

from .admin_world import (
    LISTINGS,
    TENANT,
    AdminWorld,
    bootstrap,
    build_world,
    corpus_world,
    grant_of,
    project_a_admin,
    store_state,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

USER_ID_RE = re.compile(r"usr_[0-9a-f]{32}")
GROUP_ID_RE = re.compile(r"grp_[0-9a-f]{32}")
GRANT_ID_RE = re.compile(r"gnt_[0-9a-f]{32}")
KEY_ID_RE = re.compile(r"[0-9a-f]{24}")
CPM = canary_source_id("cpm")
TECH = canary_source_id("tech")
CPM_TARGET = ResourceRef(TENANT, canary_project_id(PROJECT_A), CPM)
CPM_LABELS = (CBTW, PROJECT_A, "src_canary_cpm")


async def _search_source_ids(world: AdminWorld, key_name: str) -> frozenset[str]:
    """Return the sources a SEARCH by ``key_name`` may read, through the cached context."""
    context = await world.access.check_request(
        await world.actor(key_name), AccessRequest(Action.SEARCH)
    )
    assert context.scope is not None
    return frozenset(str(source_id) for source_id in context.scope.source_ids)


def _cpm_canary(store: InMemoryAccessStore) -> CandidateRef:
    facts = store.document("cpm", CANARY_DOCUMENT_NAME)
    assert facts.active_version_id is not None
    return CandidateRef(facts.document_id, facts.active_version_id)


@pytest.mark.asyncio
async def test_admin_flow_by_id_then_hr_user_finds_canary_cpm() -> None:
    """A bootstrapped admin wires a person to CPM by ID, and the key finds it.

    Mutants killed: ``add_member`` applying nothing, and ``issue_key`` issuing the key to
    the actor instead of the owner named; either way the new key's scope lacks CPM.
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    first = await bootstrap(world)
    actor = await world.access.context_for_key(first.key.raw_key)

    user_id = await world.admin.add_user(actor, email="hr.user@example.com", display_name="HR User")
    group_id = await world.admin.create_group(actor, name="HR")
    await world.admin.add_member(actor, group_id=group_id, user_id=user_id)
    grant_id = await world.admin.grant(
        actor, group_id=group_id, target=CPM_TARGET, role=GrantRole.READER
    )
    key = await world.admin.issue_key(
        actor,
        owner=Caller(CallerKind.USER, user_id, TENANT),
        name="hr-user-laptop",
        lifetime=timedelta(days=1),
    )

    assert USER_ID_RE.fullmatch(user_id)
    assert GROUP_ID_RE.fullmatch(group_id)
    assert GRANT_ID_RE.fullmatch(grant_id)
    assert KEY_ID_RE.fullmatch(key.key_id)
    hr_access = await world.access.context_for_key(key.raw_key)
    context = await world.access.check_request(hr_access, AccessRequest(Action.SEARCH))
    assert context.scope is not None
    assert CPM in context.scope.source_ids
    candidate = _cpm_canary(world.store)
    checked = await world.access.final_check(context.scope, [candidate], ref=lambda ref: ref)
    assert checked.kept == (candidate,)


@pytest.mark.asyncio
async def test_revoked_grant_gone_after_ttl_with_one_audit_row() -> None:
    """Engine half of a grant revocation: one audit row, and the cached scope loses CPM within 60 s.

    The vector half, counts unchanged after the revocation, is PR 14's canary test.

    Mutants killed: ``revoke_grant`` applying nothing, so no audit row and CPM stays; and
    an access cache TTL above 60 s, so the cached scope keeps CPM after 61 s.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    assert str(CPM) in await _search_source_ids(world, "hr.user")
    grant_id = await grant_of(world.store, "HR", CPM)
    audit_before = len(world.store.audit)

    await world.admin.revoke_grant(actor, grant_id=grant_id)

    revoked = [entry for entry in world.store.audit if entry.action is AuditAction.GRANT_REVOKED]
    assert [entry.target_id for entry in revoked] == [grant_id]
    assert len(world.store.audit) == audit_before + 1
    world.clock.advance(59)
    assert str(CPM) in await _search_source_ids(world, "hr.user")
    world.clock.advance(2)
    assert str(CPM) not in await _search_source_ids(world, "hr.user")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "field"),
    [
        ("misspelt_group", "group_id"),
        ("foreign_project", "project_id"),
        ("source_outside_project", "source_id"),
    ],
)
async def test_misspelt_group_or_foreign_source_refused_nothing_written(
    case: str, field: str
) -> None:
    """An unknown group or a source outside the tenant names the field.

    Mutant killed: ``grant`` maps its body's ``group_id`` to 404 as if it came from the path.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    hr = world.store.group_id("HR")
    tenantb = canary_source_id("tenantb")
    group_id, target = {
        "misspelt_group": (GroupId(hr[:-1] + ("0" if hr[-1] != "0" else "1")), CPM_TARGET),
        "foreign_project": (hr, ResourceRef(TENANT, canary_project_id(PROJECT_B), tenantb)),
        "source_outside_project": (hr, ResourceRef(TENANT, canary_project_id(PROJECT_A), tenantb)),
    }[case]
    before = store_state(world.store)

    with pytest.raises(UnknownReferenceError) as raised:
        await world.admin.grant(actor, group_id=group_id, target=target, role=GrantRole.READER)

    assert raised.value.details == {"field": field}
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_admin_of_project_a_cannot_grant_internal_engineering() -> None:
    """A project-A admin gets 404 on a project its grants never reach.

    Mutant killed: ``grant`` skips the coverage check (``_raise_unless_allowed`` removed), so
    the HR grant on internal engineering is written. Decision D9: 404, not 403.
    """
    world = corpus_world()
    actor = await project_a_admin(world)
    before = store_state(world.store)

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.grant(
            actor,
            group_id=world.store.group_id("HR"),
            target=ResourceRef(TENANT, canary_project_id(PROJECT_INTERNAL)),
            role=GrantRole.READER,
        )

    assert str(raised.value) == "not found"
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_project_admin_granting_whole_tenant_is_forbidden() -> None:
    """A project-A admin reaches the tenant but does not cover it: 403.

    Mutant killed: ``action_outcome`` replaced by a reach-only check, so the tenant grant is
    written.
    """
    world = corpus_world()
    actor = await project_a_admin(world)
    before = store_state(world.store)

    with pytest.raises(HarborAuthError) as raised:
        await world.admin.grant(
            actor,
            group_id=world.store.group_id("HR"),
            target=ResourceRef(TENANT),
            role=GrantRole.READER,
        )

    assert raised.value.forbidden is True
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_explain_eng_user_on_canary_cpm_not_allowed_no_grant() -> None:
    """No Engineering grant covers CPM.

    Mutant killed: ``explain`` deciding with the actor's grants instead of the user's, so
    the tenant admin's grant allows it.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")

    explanation = await world.admin.explain(
        actor,
        user_id=world.store.user_id("eng.user"),
        document_id=_cpm_canary(world.store).document_id,
    )

    assert explanation.allowed is False
    assert explanation.grant_id is None
    assert explanation.reason is DenyReason.NO_COVERING_GRANT
    labels = explanation.labels
    assert (labels.tenant_id, labels.project_id, labels.source_id) == CPM_LABELS


@pytest.mark.asyncio
async def test_explain_hr_user_names_hr_cpm_grant_and_labels() -> None:
    """The HR grant on CPM is the one that allows ``hr.user``.

    Mutant killed: ``explain`` deciding with the actor's grants instead of the user's, so
    the tenant admin's grant is named.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")

    explanation = await world.admin.explain(
        actor,
        user_id=world.store.user_id("hr.user"),
        document_id=_cpm_canary(world.store).document_id,
    )

    assert explanation.allowed is True
    assert explanation.grant_id == await grant_of(world.store, "HR", CPM)
    assert explanation.reason is None
    labels = explanation.labels
    assert (labels.tenant_id, labels.project_id, labels.source_id) == CPM_LABELS


@pytest.mark.asyncio
async def test_service_key_rotation_with_one_hour_grace() -> None:
    """Both secrets work during the grace, then only the new one.

    Each probe uses a fresh access service, as a newly started process would. A process
    that cached the old key's context just before the grace ended may still accept the
    old secret for up to one cache TTL (60 s) after it.

    Mutant killed: ``rotate_key`` ends the grace at ``now + lifetime`` instead of
    ``now + grace``.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    old_raw = world.raw_keys["workflow.service"]

    new = await world.admin.rotate_key(
        actor,
        key_id=world.store.key_id("workflow.service"),
        grace=timedelta(hours=1),
        lifetime=timedelta(days=7),
    )

    workflow_group = world.store.group_id("Workflow-Service")
    assert new.owner == Caller(CallerKind.SERVICE, workflow_group, TENANT)
    world.clock.advance(30 * 60)
    old_key_id = world.store.key_id("workflow.service")
    assert (await world.fresh_access().context_for_key(old_raw)).key_id == old_key_id
    assert (await world.fresh_access().context_for_key(new.raw_key)).key_id == new.key_id
    world.clock.advance(31 * 60)
    with pytest.raises(HarborAuthError):
        await world.fresh_access().context_for_key(old_raw)
    assert (await world.fresh_access().context_for_key(new.raw_key)).key_id == new.key_id


@pytest.mark.asyncio
async def test_delete_hr_group_while_granted_refused_listing_grants() -> None:
    """A group with grants and members is not deleted, and the error lists them.

    Mutant killed: the in-use check removed from the store's group deletion, so the
    granted group is deleted.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    hr = world.store.group_id("HR")
    hr_grants = await world.store.list_grants(TENANT, group_id=hr, limit=100, after=None)
    before = store_state(world.store)

    with pytest.raises(HarborInUseError) as raised:
        await world.admin.delete_group(actor, group_id=hr)

    assert raised.value.details["grant_ids"] == sorted(g.grant_id for g in hr_grants.items)
    assert raised.value.details["member_user_ids"] == [world.store.user_id("hr.user")]
    assert store_state(world.store) == before


@pytest.mark.asyncio
async def test_add_existing_membership_refused_naming_it_no_audit() -> None:
    """A second identical membership names the existing one.

    Mutant killed: the store's duplicate membership check removed, so a second audit row
    is written for a change that changes nothing.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    hr = world.store.group_id("HR")
    hr_user = world.store.user_id("hr.user")
    before = store_state(world.store)

    with pytest.raises(HarborAlreadyExistsError) as raised:
        await world.admin.add_member(actor, group_id=hr, user_id=hr_user)

    assert raised.value.details == {"existing_id": f"{hr}:{hr_user}"}
    assert store_state(world.store) == before


@dataclass(frozen=True)
class _Inputs:
    """Inputs with which every admin change would succeed for the tenant admin.

    Attributes:
        empty_group: A group with no grants, members or keys.
        hr: The HR group.
        hr_user: ``hr.user``, a member of HR.
        nogroup_user: ``nogroup.user``, a member of no group.
        hr_key: ``hr.user``'s unrevoked key.
        hr_cpm_grant_id: HR's reader grant on CPM.
        hr_cpm_target: Target of that grant.
        cpm_canary: CPM's canary document.
    """

    empty_group: GroupId
    hr: GroupId
    hr_user: UserId
    nogroup_user: UserId
    hr_key: ApiKeyId
    hr_cpm_grant_id: GrantId
    hr_cpm_target: ResourceRef
    cpm_canary: DocumentId


async def _inputs(world: AdminWorld) -> _Inputs:
    admin = await world.actor("acl.admin")
    store = world.store
    grant_id = await grant_of(store, "HR", CPM)
    found = await store.find_grant(TENANT, grant_id)
    assert found is not None
    return _Inputs(
        empty_group=await world.admin.create_group(admin, name="Empty"),
        hr=store.group_id("HR"),
        hr_user=store.user_id("hr.user"),
        nogroup_user=store.user_id("nogroup.user"),
        hr_key=store.key_id("hr.user"),
        hr_cpm_grant_id=grant_id,
        hr_cpm_target=found.target,
        cpm_canary=_cpm_canary(store).document_id,
    )


_Change = Callable[[AccessAdminService, CallerAccess, _Inputs], Awaitable[object]]

_CHANGES: dict[str, _Change] = {
    "add_user": lambda admin, actor, i: admin.add_user(
        actor, email="new.hire@example.com", display_name="New Hire"
    ),
    "create_group": lambda admin, actor, i: admin.create_group(actor, name="Contractors"),
    "add_member": lambda admin, actor, i: admin.add_member(
        actor, group_id=i.hr, user_id=i.nogroup_user
    ),
    "remove_member": lambda admin, actor, i: admin.remove_member(
        actor, group_id=i.hr, user_id=i.hr_user
    ),
    "delete_group": lambda admin, actor, i: admin.delete_group(actor, group_id=i.empty_group),
    "grant": lambda admin, actor, i: admin.grant(
        actor,
        group_id=i.hr,
        target=ResourceRef(TENANT, canary_project_id(PROJECT_A), TECH),
        role=GrantRole.READER,
    ),
    "revoke_grant": lambda admin, actor, i: admin.revoke_grant(actor, grant_id=i.hr_cpm_grant_id),
    "issue_key": lambda admin, actor, i: admin.issue_key(
        actor,
        owner=Caller(CallerKind.USER, i.nogroup_user, TENANT),
        name="made-by-reader",
        lifetime=timedelta(days=1),
    ),
    "revoke_key": lambda admin, actor, i: admin.revoke_key(
        actor, key_id=i.hr_key, reason="left the company"
    ),
    "rotate_key": lambda admin, actor, i: admin.rotate_key(
        actor, key_id=i.hr_key, grace=timedelta(hours=1), lifetime=timedelta(days=1)
    ),
    "explain": lambda admin, actor, i: admin.explain(
        actor, user_id=i.hr_user, document_id=i.cpm_canary
    ),
}


def _authorization_target(method: str, inputs: _Inputs) -> ResourceRef:
    """Return what ``method`` is authorized against: its grant target, else the tenant."""
    if method == "grant":
        return ResourceRef(TENANT, canary_project_id(PROJECT_A), TECH)
    if method == "revoke_grant":
        return inputs.hr_cpm_target
    return ResourceRef(TENANT)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(_CHANGES))
async def test_every_admin_change_refused_without_admin_grant(method: str) -> None:
    """A reader is refused every admin function, and nothing is written.

    The error follows ``action_outcome``: 404 where the reader's grants never reach the
    target, 403 where they reach it without an admin grant covering it.

    Mutant killed: any one method without its admin check (the ``_require_tenant_admin`` or
    ``_raise_unless_allowed`` line of that method removed).
    """
    world = corpus_world()
    inputs = await _inputs(world)
    actor = await world.actor("eng.user")
    _, fresh_grants = await world.store.caller_grants(actor.caller)
    outcome = action_outcome(
        fresh_grants, Action.MANAGE_ACCESS, _authorization_target(method, inputs)
    )
    assert outcome is not ActionOutcome.ALLOWED
    expected = HarborNotFoundError if outcome is ActionOutcome.NOT_FOUND else HarborAuthError
    before = store_state(world.store)
    applies = world.store.calls["apply"]

    with pytest.raises(expected) as raised:
        await _CHANGES[method](world.admin, actor, inputs)

    assert type(raised.value) is expected
    if isinstance(raised.value, HarborAuthError):
        assert raised.value.forbidden is True
    assert store_state(world.store) == before
    assert world.store.calls["apply"] == applies


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(_CHANGES))
async def test_every_admin_change_allowed_for_tenant_admin(method: str) -> None:
    """The positive twin of the refusal test: its inputs succeed for the tenant admin."""
    world = corpus_world()
    inputs = await _inputs(world)
    actor = await world.actor("acl.admin")
    audit_before = len(world.store.audit)

    await _CHANGES[method](world.admin, actor, inputs)

    expected_rows = 0 if method == "explain" else 1
    assert len(world.store.audit) == audit_before + expected_rows


_TENANT_WIDE = [name for name in _CHANGES if name not in {"grant", "revoke_grant"}]
_TENANT_LISTINGS = [name for name in LISTINGS if name != "list_grants"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _TENANT_WIDE + _TENANT_LISTINGS)
async def test_every_tenant_admin_method_refused_for_project_admin(method: str) -> None:
    """An admin of project A only is refused every tenant-wide function with 403.

    Otherwise it could add itself to the tenant admins, issue a key for another user,
    explain a document of another project or list the tenant's users.

    Mutant killed: ``_require_tenant_admin`` accepts any admin grant in the tenant (A2).
    """
    world = corpus_world()
    inputs = await _inputs(world)
    actor = await project_a_admin(world)
    before = store_state(world.store)
    applies = world.store.calls["apply"]

    with pytest.raises(HarborAuthError) as raised:
        if method in LISTINGS:
            await LISTINGS[method](world, actor)
        else:
            await _CHANGES[method](world.admin, actor, inputs)

    assert raised.value.forbidden is True
    assert store_state(world.store) == before
    assert world.store.calls["apply"] == applies
