"""Admin stories end to end over one in-memory store: wiring, revocation, explain and refusals."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthError,
    HarborInUseError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.schemas.ids import GroupId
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
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import Caller, CallerKind, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import AccessRequest

from .admin_world import (
    ADMIN_CHANGES,
    LISTINGS,
    TENANT,
    AdminInputs,
    AdminWorld,
    admin_inputs,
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
EMPLOYEES = canary_source_id("employees")
TECH = canary_source_id("tech")
EMPLOYEES_TARGET = ResourceRef(TENANT, canary_project_id(PROJECT_A), EMPLOYEES)
EMPLOYEES_LABELS = (TENANT_A, PROJECT_A, "src_canary_employees")


async def _search_source_ids(world: AdminWorld, key_name: str) -> frozenset[str]:
    """Return the sources a SEARCH by ``key_name`` may read, through the cached context."""
    context = await world.access.check_request(
        await world.actor(key_name), AccessRequest(Action.SEARCH)
    )
    assert context.scope is not None
    return frozenset(str(source_id) for source_id in context.scope.source_ids)


def _employees_canary(store: InMemoryAccessStore) -> CandidateRef:
    facts = store.document("employees", CANARY_DOCUMENT_NAME)
    assert facts.active_version_id is not None
    return CandidateRef(facts.document_id, facts.active_version_id)


@pytest.mark.asyncio
async def test_admin_flow_by_id_then_hr_user_finds_canary_employees() -> None:
    """A bootstrapped admin wires a person to EMPLOYEES by ID, and the key finds it.

    Mutants killed: ``add_member`` applying nothing, and ``issue_key`` issuing the key to
    the actor instead of the owner named; either way the new key's scope lacks EMPLOYEES.
    """
    world = build_world(InMemoryAccessStore.resources_only(CANARY_CORPUS))
    first = await bootstrap(world)
    actor = await world.access.context_for_key(first.key.raw_key)

    user_id = await world.admin.add_user(actor, email="hr.user@example.com", display_name="HR User")
    group_id = await world.admin.create_group(actor, name="HR")
    await world.admin.add_member(actor, group_id=group_id, user_id=user_id)
    grant_id = await world.admin.grant(
        actor, group_id=group_id, target=EMPLOYEES_TARGET, role=GrantRole.READER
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
    assert EMPLOYEES in context.scope.source_ids
    candidate = _employees_canary(world.store)
    checked = await world.access.final_check(context.scope, [candidate], ref=lambda ref: ref)
    assert checked.kept == (candidate,)


@pytest.mark.asyncio
async def test_revoked_grant_gone_after_ttl_with_one_audit_row() -> None:
    """Engine half of a grant revocation: one audit row, and the cached scope loses EMPLOYEES within 60 s.

    The vector half, points and vectors unchanged after the revocation, is
    ``test_revoked_hr_employees_grant_drops_employees_without_touching_vectors`` in the runtime ACL tests.

    Mutants killed: ``revoke_grant`` applying nothing, so no audit row and EMPLOYEES stays; and
    an access cache TTL above 60 s, so the cached scope keeps EMPLOYEES after 61 s.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    assert str(EMPLOYEES) in await _search_source_ids(world, "hr.user")
    grant_id = await grant_of(world.store, "HR", EMPLOYEES)
    audit_before = len(world.store.audit)

    await world.admin.revoke_grant(actor, grant_id=grant_id)

    revoked = [entry for entry in world.store.audit if entry.action is AuditAction.GRANT_REVOKED]
    assert [entry.target_id for entry in revoked] == [grant_id]
    assert len(world.store.audit) == audit_before + 1
    world.clock.advance(59)
    assert str(EMPLOYEES) in await _search_source_ids(world, "hr.user")
    world.clock.advance(2)
    assert str(EMPLOYEES) not in await _search_source_ids(world, "hr.user")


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
        "misspelt_group": (GroupId(hr[:-1] + ("0" if hr[-1] != "0" else "1")), EMPLOYEES_TARGET),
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
async def test_explain_eng_user_on_canary_employees_not_allowed_no_grant() -> None:
    """No Engineering grant covers EMPLOYEES.

    Mutant killed: ``explain`` deciding with the actor's grants instead of the user's, so
    the tenant admin's grant allows it.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")

    explanation = await world.admin.explain(
        actor,
        user_id=world.store.user_id("eng.user"),
        document_id=_employees_canary(world.store).document_id,
    )

    assert explanation.allowed is False
    assert explanation.grant_id is None
    assert explanation.reason is DenyReason.NO_COVERING_GRANT
    labels = explanation.labels
    assert (labels.tenant_id, labels.project_id, labels.source_id) == EMPLOYEES_LABELS


@pytest.mark.asyncio
async def test_explain_hr_user_names_hr_employees_grant_and_labels() -> None:
    """The HR grant on EMPLOYEES is the one that allows ``hr.user``.

    Mutant killed: ``explain`` deciding with the actor's grants instead of the user's, so
    the tenant admin's grant is named.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")

    explanation = await world.admin.explain(
        actor,
        user_id=world.store.user_id("hr.user"),
        document_id=_employees_canary(world.store).document_id,
    )

    assert explanation.allowed is True
    assert explanation.grant_id == await grant_of(world.store, "HR", EMPLOYEES)
    assert explanation.reason is None
    labels = explanation.labels
    assert (labels.tenant_id, labels.project_id, labels.source_id) == EMPLOYEES_LABELS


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


def _authorization_target(method: str, inputs: AdminInputs) -> ResourceRef:
    """Return what ``method`` is authorized against: its grant target, else the tenant."""
    if method == "grant":
        return ResourceRef(TENANT, canary_project_id(PROJECT_A), TECH)
    if method == "revoke_grant":
        return inputs.hr_employees_target
    return ResourceRef(TENANT)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(ADMIN_CHANGES))
async def test_every_admin_change_refused_without_admin_grant(method: str) -> None:
    """A reader is refused every admin function, and nothing is written.

    The error follows ``action_outcome``: 404 where the reader's grants never reach the
    target, 403 where they reach it without an admin grant covering it.

    Mutant killed: any one method without its admin check (the ``_require_tenant_admin`` or
    ``_raise_unless_allowed`` line of that method removed).
    """
    world = corpus_world()
    inputs = await admin_inputs(world)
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
        await ADMIN_CHANGES[method](world.admin, actor, inputs)

    assert type(raised.value) is expected
    if isinstance(raised.value, HarborAuthError):
        assert raised.value.forbidden is True
    assert store_state(world.store) == before
    assert world.store.calls["apply"] == applies


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(ADMIN_CHANGES))
async def test_every_admin_change_allowed_for_tenant_admin(method: str) -> None:
    """The positive twin of the refusal test: its inputs succeed for the tenant admin."""
    world = corpus_world()
    inputs = await admin_inputs(world)
    actor = await world.actor("acl.admin")
    audit_before = len(world.store.audit)

    await ADMIN_CHANGES[method](world.admin, actor, inputs)

    expected_rows = 0 if method == "explain" else 1
    assert len(world.store.audit) == audit_before + expected_rows


_TENANT_WIDE = [name for name in ADMIN_CHANGES if name not in {"grant", "revoke_grant"}]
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
    inputs = await admin_inputs(world)
    actor = await project_a_admin(world)
    before = store_state(world.store)
    applies = world.store.calls["apply"]

    with pytest.raises(HarborAuthError) as raised:
        if method in LISTINGS:
            await LISTINGS[method](world, actor)
        else:
            await ADMIN_CHANGES[method](world.admin, actor, inputs)

    assert raised.value.forbidden is True
    assert store_state(world.store) == before
    assert world.store.calls["apply"] == applies
