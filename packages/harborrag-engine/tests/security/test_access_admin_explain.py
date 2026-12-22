"""Why a user or a key may read a document, as ``explain`` and ``explain_key`` answer it."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import replace

import pytest

from harborrag_core.contracts.errors import HarborAuthError, HarborNotFoundError
from harborrag_core.schemas.ids import ApiKeyId, DocumentId
from harborrag_core.security.access_rules import DenyReason, DocumentFacts
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    CANARY_ISSUED_AT,
    canary_source_id,
)
from harborrag_core.testing.access_fakes import InMemoryAccessStore

from .admin_world import (
    AdminWorld,
    assert_identical_not_found,
    build_world,
    corpus_world,
    grant_of,
    loaded_access,
    project_a_admin,
    store_state,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

EMPLOYEES = canary_source_id("employees")
TECH = canary_source_id("tech")


class _NoActiveVersionStore(InMemoryAccessStore):
    """A store whose documents have no ACTIVE version."""

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        facts = await super().document_facts(document_ids)
        return {key: replace(value, active_version_id=None) for key, value in facts.items()}


def _document(world: AdminWorld, source_key: str = "employees") -> DocumentId:
    return world.store.document(source_key, CANARY_DOCUMENT_NAME).document_id


@pytest.mark.parametrize(
    ("user", "reason"),
    [("eng.user", DenyReason.NO_COVERING_GRANT), ("hr.user", DenyReason.NOT_ACTIVE)],
)
async def test_a_missing_grant_is_the_reason_even_without_an_active_version(
    user: str, reason: DenyReason
) -> None:
    """Publishing the document would not let a user without a grant read it, so say so.

    Kills the mutants: the ACTIVE version checked before the grants; and no version passed
    as a match for no ACTIVE version, which allows the user who holds a grant.
    """
    store, raw_keys = _NoActiveVersionStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    world = build_world(store, raw_keys)
    actor = await world.actor("acl.admin")

    explanation = await world.admin.explain(
        actor, user_id=world.store.user_id(user), document_id=_document(world)
    )

    assert (explanation.allowed, explanation.grant_id) == (False, None)
    assert explanation.reason is reason
    assert explanation.labels.source_id == str(EMPLOYEES)


async def test_a_live_personal_key_is_explained_by_its_users_grant() -> None:
    """Kills the mutant: the actor's grants decide, so the tenant admin's grant is named."""
    world = corpus_world()
    actor = await world.actor("acl.admin")

    explanation = await world.admin.explain_key(
        actor, key_id=world.store.key_id("hr.user"), document_id=_document(world)
    )

    assert explanation.allowed
    assert explanation.grant_id == await grant_of(world.store, "HR", EMPLOYEES)
    assert explanation.reason is None
    assert explanation.labels.source_id == str(EMPLOYEES)


async def test_a_service_key_is_explained_by_its_groups_grant() -> None:
    """Kills the mutant: the key's owner always read as a user, which finds no grant."""
    world = corpus_world()
    actor = await world.actor("acl.admin")
    key_id = world.store.key_id("workflow.service")

    allowed = await world.admin.explain_key(
        actor, key_id=key_id, document_id=_document(world, "tech")
    )
    refused = await world.admin.explain_key(actor, key_id=key_id, document_id=_document(world))

    assert allowed.grant_id == await grant_of(world.store, "Workflow-Service", TECH)
    assert (refused.allowed, refused.reason) == (False, DenyReason.NO_COVERING_GRANT)


@pytest.mark.parametrize("ending", ["revoked", "expired"])
async def test_a_dead_key_reads_nothing_whatever_its_owner_may_read(ending: str) -> None:
    """Kills the mutants: a revoked key, or an expired one, explained as its live owner."""
    world = corpus_world()
    actor = await world.actor("acl.admin")
    key_id = world.store.key_id("hr.user")
    if ending == "revoked":
        await world.admin.revoke_key(actor, key_id=key_id, reason="laptop lost")
    else:
        world.store.set_key_expiry("hr.user", world.clock.wall())

    explanation = await world.admin.explain_key(actor, key_id=key_id, document_id=_document(world))

    assert (explanation.allowed, explanation.grant_id) == (False, None)
    assert explanation.reason is DenyReason.KEY_NOT_LIVE
    assert explanation.labels.source_id == str(EMPLOYEES)


async def test_a_key_of_another_environment_reads_nothing_here() -> None:
    """This server refuses a ``staging`` key, whatever its owner may read.

    Kills the mutant: the key's environment left out, so its use here is explained as
    allowed while the request with it answers 401.
    """
    store, raw_keys = InMemoryAccessStore.from_corpus(
        CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
    )
    world = build_world(store, raw_keys, environment="staging")
    actor = await loaded_access(store, "acl.admin")

    explanation = await world.admin.explain_key(
        actor, key_id=store.key_id("hr.user"), document_id=_document(world)
    )

    assert (explanation.allowed, explanation.grant_id) == (False, None)
    assert explanation.reason is DenyReason.KEY_NOT_LIVE


@pytest.mark.parametrize("case", ["unknown_key", "foreign_key", "foreign_document"])
async def test_an_unknown_or_foreign_key_or_document_is_the_one_not_found(case: str) -> None:
    """Kills the mutants: a key, or a document, of another tenant explained."""
    world = corpus_world()
    actor = await world.actor("acl.admin")
    key_id, document_id = world.store.key_id("hr.user"), _document(world)
    if case == "unknown_key":
        key_id = ApiKeyId("f" * 24)
    elif case == "foreign_key":
        key_id = world.store.key_id("tenantb.user")
    else:
        document_id = _document(world, "tenantb")

    with pytest.raises(HarborNotFoundError) as raised:
        await world.admin.explain_key(actor, key_id=key_id, document_id=document_id)

    assert_identical_not_found(raised.value)


async def test_a_project_admin_cannot_explain_a_key() -> None:
    """Keys belong to the whole tenant, so a project admin is refused as for ``explain``.

    Kills the mutant: ``explain_key`` without the tenant admin check.
    """
    world = corpus_world()
    actor = await project_a_admin(world)
    before = store_state(world.store)

    with pytest.raises(HarborAuthError) as raised:
        await world.admin.explain_key(
            actor, key_id=world.store.key_id("hr.user"), document_id=_document(world)
        )

    assert raised.value.forbidden
    assert store_state(world.store) == before


async def test_explain_follows_a_revoked_grant_within_the_cache_limit() -> None:
    """HARBORRAG-1551 AC2: the user loses the document, and one audit row records it.

    The explanation reads the store fresh, so it changes at once; 60 seconds later the
    user's own cached context has ended too. Kills the mutants: ``explain`` answering from
    a cached context, and the revocation audited twice or not at all.
    """
    world = corpus_world()
    actor = await world.actor("acl.admin")
    user = {"user_id": world.store.user_id("hr.user"), "document_id": _document(world)}
    before = await world.admin.explain(actor, **user)
    assert before.grant_id is not None
    audited = len(world.store.audit)

    await world.admin.revoke_grant(actor, grant_id=before.grant_id)
    world.clock.advance(60)

    after = await world.admin.explain(actor, **user)
    assert (after.allowed, after.grant_id) == (False, None)
    assert after.reason is DenyReason.NO_COVERING_GRANT
    (revocation,) = world.store.audit[audited:]
    assert (revocation.action.value, revocation.target_id) == ("grant.revoked", before.grant_id)
    assert before.grant_id not in {
        grant.grant_id for grant in (await world.actor("hr.user")).grants
    }
