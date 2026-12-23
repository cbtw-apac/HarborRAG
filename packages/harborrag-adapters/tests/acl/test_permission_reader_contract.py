"""Every PermissionReader behaves as the port says: the in-memory store and the SQL reader."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.ports.access import LoadedKey, PermissionReader
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, GroupId, ProjectId, SourceId, TenantId
from harborrag_core.security.access_rules import DenyReason, Narrowing, read_decision
from harborrag_core.security.api_keys import hash_matches
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    CANARY_ISSUED_AT,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    CanaryDocument,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_version_id,
)
from harborrag_core.security.grants import Caller, CallerKind, GrantRole, ResourceRef, covers

from .conftest import PermissionWorld

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

TENANT = TenantId(TENANT_A)
LOOKUPS = ("load_key", "caller_grants", "locate", "document_facts")
EMPLOYEES_CANARY = CanaryDocument("employees", CANARY_DOCUMENT_NAME, "")
TENANT_B_GROUP = "B-Staff"
UNGRANTED_TENANT_B = replace(
    CANARY_CORPUS,
    grants=tuple(grant for grant in CANARY_CORPUS.grants if grant.group_name != TENANT_B_GROUP),
)
"""The corpus without CANARY-TENANT-B's own grant.

A group holds at most one grant per target, and the database counts its own tenant and every
tenant as one target.
"""


async def _load(world: PermissionWorld, key_name: str) -> LoadedKey:
    """Load the key ``key_name``, which must exist."""
    loaded = await world.reader.load_key(world.key_id(key_name))
    assert loaded is not None
    return loaded


def _lookup(
    reader: PermissionReader, method: str, loaded: LoadedKey
) -> Callable[[], Awaitable[object]]:
    """Return a call of ``method`` that reads several rows: groups, grants, items, documents."""
    canary_ids = [canary_document_id(document) for document in CANARY_CORPUS.documents]
    calls: dict[str, Callable[[], Awaitable[object]]] = {
        "load_key": lambda: reader.load_key(loaded.key_id),
        "caller_grants": lambda: reader.caller_grants(loaded.caller),
        "locate": lambda: reader.locate(
            TENANT,
            Narrowing(
                project_ids=frozenset({canary_project_id(PROJECT_A), ProjectId("missing")}),
                source_ids=frozenset({canary_source_id("employees"), canary_source_id("tenantb")}),
            ),
        ),
        "document_facts": lambda: reader.document_facts(canary_ids),
    }
    return calls[method]


async def test_reader_is_a_permission_reader(permission_world: PermissionWorld) -> None:
    """Kills the mutant that drops one of the port's four methods."""
    assert isinstance(permission_world.reader, PermissionReader)


@pytest.mark.parametrize("method", LOOKUPS)
async def test_failing_store_raises_unavailable_on_every_method(
    method: str, permission_world: PermissionWorld
) -> None:
    """Kills the mutant that swallows a store error and returns a partial or empty result."""
    loaded = await _load(permission_world, "hr.user")
    await permission_world.break_store()

    with pytest.raises(HarborAuthorizationUnavailableError) as raised:
        await _lookup(permission_world.reader, method, loaded)()

    assert str(raised.value) == "permission store unavailable"


async def test_load_key_returns_owner_groups_and_grants_for_hr_user(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant that folds grants by group, keeping one grant per group."""
    world = permission_world
    raw = world.raw_keys["hr.user"]

    loaded = await _load(world, "hr.user")

    assert loaded.caller.kind is CallerKind.USER
    assert loaded.caller.id == world.user_id("hr.user")
    assert loaded.caller.tenant_id == TENANT
    assert loaded.group_ids == {world.group_id("HR"), world.group_id("Recruitment")}
    targets = {(g.group_id, g.target.source_id, g.role) for g in loaded.grants}
    assert targets == {
        (world.group_id("HR"), canary_source_id("employees"), GrantRole.READER),
        (world.group_id("HR"), canary_source_id("recruiting"), GrantRole.READER),
        (world.group_id("Recruitment"), canary_source_id("recruiting"), GrantRole.READER),
    }
    assert len(loaded.grants) == len(targets)
    assert hash_matches(raw, loaded.secret_hash)
    assert loaded.environment == "dev"
    assert loaded.expires_at == CANARY_ISSUED_AT + timedelta(days=90)
    assert loaded.revoked_at is None
    assert isinstance(loaded.grants, tuple)
    assert isinstance(loaded.group_ids, frozenset)


async def test_load_key_for_service_key_acts_as_its_group(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant that builds a service key's caller as a user."""
    loaded = await _load(permission_world, "workflow.service")

    group = permission_world.group_id("Workflow-Service")
    assert loaded.caller.kind is CallerKind.SERVICE
    assert loaded.caller.id == group
    assert loaded.group_ids == {group}
    assert [g.target.source_id for g in loaded.grants] == [canary_source_id("tech")]


async def test_load_key_for_user_without_group_has_nothing(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant that joins memberships on the tenant alone, not the user."""
    loaded = await _load(permission_world, "nogroup.user")

    assert loaded.group_ids == frozenset()
    assert loaded.grants == ()


async def test_load_key_unknown_key_is_none(permission_world: PermissionWorld) -> None:
    """Kills the mutant without the ``key_id`` filter, which loads some other key."""
    assert await permission_world.reader.load_key(ApiKeyId("0" * 24)) is None


async def test_load_key_keeps_a_moved_keys_legacy_owner(
    permission_world: PermissionWorld,
) -> None:
    """A key moved by migration 0055 loads with its old owner; every other key has none.

    Kills the mutant: ``legacy_owner`` left out of the key statement, so a moved key acts as
    its group over HTTP and its conversations are lost.
    """
    await permission_world.set_legacy_owner("workflow.service", "user-alex")

    moved = await _load(permission_world, "workflow.service")
    other = await _load(permission_world, "hr.user")

    assert (moved.legacy_owner, other.legacy_owner) == ("user-alex", None)
    assert moved.caller.id == permission_world.group_id("Workflow-Service")


async def test_load_key_datetimes_are_timezone_aware(permission_world: PermissionWorld) -> None:
    """Expiry and revocation come back timezone-aware UTC, so the engine can compare them.

    Kills the mutant ``sa.DateTime`` in place of ``UTCDateTime``. It dies on SQLite only,
    because asyncpg already returns aware values for ``timestamptz``.
    """
    revoked_at = datetime(2026, 2, 1, 8, 30, tzinfo=UTC)
    await permission_world.revoke_key("hr.user", revoked_at)

    loaded = await _load(permission_world, "hr.user")

    assert loaded.revoked_at == revoked_at
    assert loaded.revoked_at is not None
    for value in (loaded.expires_at, loaded.revoked_at):
        assert value.tzinfo is not None
        assert value.utcoffset() == timedelta(0)


async def test_caller_grants_match_load_key(permission_world: PermissionWorld) -> None:
    """Kills the mutant that reads a user's memberships without the user filter."""
    for key_name in ("hr.user", "eng.user", "workflow.service"):
        loaded = await _load(permission_world, key_name)

        groups, grants = await permission_world.reader.caller_grants(loaded.caller)

        assert (groups, grants) == (loaded.group_ids, loaded.grants)


async def test_caller_grants_of_unknown_service_group_is_empty(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant that gives an unknown service group its own ID as a group."""
    stranger = Caller(CallerKind.SERVICE, GroupId("grp_unknown"), TENANT)

    assert await permission_world.reader.caller_grants(stranger) == (frozenset(), ())


async def test_caller_grants_of_a_group_without_grants_names_the_group(
    permission_world: PermissionWorld,
) -> None:
    """A group whose only grant is revoked still counts, as a service and for its members.

    ``GET /v1/admin/grants?group_id=`` relies on this to tell an existing group, an empty
    page, from an unknown one, a 404. Kills the mutant that reads the groups through an
    inner join on their grants, which drops a group that holds none.
    """
    recruitment = permission_world.group_id("Recruitment")
    await permission_world.revoke_grant("Recruitment", "recruiting")
    hr_user = await _load(permission_world, "hr.user")

    as_service = await permission_world.reader.caller_grants(
        Caller(CallerKind.SERVICE, recruitment, TENANT)
    )
    groups, grants = await permission_world.reader.caller_grants(hr_user.caller)

    assert as_service == (frozenset({recruitment}), ())
    assert groups == {permission_world.group_id("HR"), recruitment}
    assert {grant.group_id for grant in grants} == {permission_world.group_id("HR")}


@pytest.mark.parametrize("key_name", ["hr.user", "workflow.service"])
async def test_caller_grants_of_a_caller_named_with_another_tenant_is_empty(
    key_name: str, permission_world: PermissionWorld
) -> None:
    """Only groups of the caller's own tenant count, for a person and for a service.

    Kills the mutant that ignores ``caller.tenant_id`` and returns the groups anyway.
    """
    loaded = await _load(permission_world, key_name)
    elsewhere = Caller(loaded.caller.kind, loaded.caller.id, TenantId(TENANT_B))

    assert await permission_world.reader.caller_grants(elsewhere) == (frozenset(), ())


@pytest.mark.parametrize("key_name", ["hr.user", "eng.user"])
async def test_grants_are_ordered_by_grant_id(
    key_name: str, permission_world: PermissionWorld
) -> None:
    """``load_key`` and ``caller_grants`` both return grants ordered by grant ID.

    Both worlds give the corpus grants descending IDs, so corpus or insertion order is never
    sorted. Kills the mutants: the SQL ``ORDER BY grant_id`` dropped, and the fake returning
    grants in corpus order.
    """
    loaded = await _load(permission_world, key_name)
    _, grants = await permission_world.reader.caller_grants(loaded.caller)

    for ordered in (loaded.grants, grants):
        assert [grant.grant_id for grant in ordered] == sorted(g.grant_id for g in ordered)


async def test_revoke_grant_removes_that_grant_only(permission_world: PermissionWorld) -> None:
    """A deleted grant is gone from the next lookup and the others stay.

    Kills the mutant that joins grants on the tenant, not the group, so other groups'
    grants come back.
    """
    await permission_world.revoke_grant("HR", "employees")

    loaded = await _load(permission_world, "hr.user")

    assert {g.target.source_id for g in loaded.grants} == {canary_source_id("recruiting")}
    assert len(loaded.grants) == 2
    with pytest.raises(KeyError):
        await permission_world.revoke_grant("HR", "employees")


async def test_revoke_key_and_set_key_expiry(permission_world: PermissionWorld) -> None:
    """Kills the mutant that never reads ``revoked_at``, so a revoked key looks live."""
    at = datetime(2026, 2, 1, tzinfo=UTC)

    await permission_world.revoke_key("hr.user", at)
    await permission_world.set_key_expiry("hr.user", at)
    loaded = await _load(permission_world, "hr.user")

    assert loaded.revoked_at == at
    assert loaded.expires_at == at


async def test_canary_grants_per_key(permission_world: PermissionWorld) -> None:
    """Each canary key holds exactly its corpus grants.

    Kills the mutants: grants joined to every group of the tenant, and grants of another
    caller's groups.
    """
    hr = await _load(permission_world, "hr.user")
    eng = await _load(permission_world, "eng.user")
    tenant_b = await _load(permission_world, "tenantb.user")

    assert {(g.target, g.role) for g in hr.grants} == {
        (ResourceRef(TENANT, canary_project_id(PROJECT_A), canary_source_id(key)), GrantRole.READER)
        for key in ("employees", "recruiting")
    }
    assert {(g.target, g.role) for g in eng.grants} == {
        (
            ResourceRef(TENANT, canary_project_id(PROJECT_A), canary_source_id("tech")),
            GrantRole.READER,
        ),
        (ResourceRef(TENANT, canary_project_id(PROJECT_INTERNAL)), GrantRole.READER),
    }
    assert {(g.target, g.role) for g in tenant_b.grants} == {
        (ResourceRef(TenantId(TENANT_B)), GrantRole.READER)
    }
    internal = ResourceRef(TENANT, canary_project_id(PROJECT_INTERNAL))
    assert not any(covers(grant.target, internal) for grant in hr.grants)


@pytest.mark.parametrize("world_corpus", [UNGRANTED_TENANT_B], ids=["ungranted-tenant-b"])
async def test_grant_over_every_tenant_belongs_to_the_groups_own_tenant(
    permission_world: PermissionWorld,
) -> None:
    """A grant over every tenant for a CANARY-TENANT-B group is stored in CANARY-TENANT-B.

    Mutant killed: a world that stores the grant in CANARY-TENANT-A whatever group it names,
    so the same test reads another grant from the in-memory store than from the database.
    """
    await permission_world.grant_every_tenant(TENANT_B_GROUP)

    loaded = await _load(permission_world, "tenantb.user")

    every_tenant = ResourceRef(TenantId(TENANT_B), all_tenants=True)
    group_id = permission_world.group_id(TENANT_B_GROUP)
    assert [(grant.group_id, grant.target, grant.role) for grant in loaded.grants] == [
        (group_id, every_tenant, GrantRole.READER)
    ]


async def test_readable_versions_hr_active_only_eng_none(
    permission_world: PermissionWorld,
) -> None:
    """HR reads EMPLOYEES's ACTIVE version only; Engineering reads neither version.

    Kills the mutant that leaves the ACTIVE version out of the facts.
    """
    document_id = canary_document_id(EMPLOYEES_CANARY)
    facts = await permission_world.reader.document_facts([document_id])
    hr = await _load(permission_world, "hr.user")
    eng = await _load(permission_world, "eng.user")
    retired, active = canary_version_id(EMPLOYEES_CANARY, 1), canary_version_id(EMPLOYEES_CANARY, 2)

    assert read_decision(hr.grants, facts[document_id], active).allowed
    assert read_decision(hr.grants, facts[document_id], retired).reason is DenyReason.NOT_ACTIVE
    assert not read_decision(eng.grants, facts[document_id], active).allowed
    assert not read_decision(eng.grants, facts[document_id], retired).allowed


async def test_locate_returns_existing_items_of_any_tenant_and_skips_unknown(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant that filters the named items by the request's tenant."""
    narrowing = Narrowing(
        project_ids=frozenset({canary_project_id(PROJECT_B), ProjectId("missing")}),
        source_ids=frozenset({canary_source_id("tenantb"), SourceId("src_missing")}),
    )

    located = await permission_world.reader.locate(TENANT, narrowing)

    assert dict(located.projects) == {canary_project_id(PROJECT_B): TENANT_B}
    assert dict(located.sources) == {
        canary_source_id("tenantb"): ResourceRef(
            TenantId(TENANT_B), canary_project_id(PROJECT_B), canary_source_id("tenantb")
        )
    }


@pytest.mark.parametrize(
    ("tenant", "exists"),
    [(TENANT_A, True), (TENANT_B, True), ("CANARY-NOPE", False)],
    ids=["CANARY-TENANT-A-True", "CANARY-TENANT-B-True", "CANARY-NOPE-False"],
)
async def test_locate_reports_whether_the_request_tenant_exists(
    *, tenant: str, exists: bool, permission_world: PermissionWorld
) -> None:
    """Kills the mutants that always report the tenant as existing, or as missing."""
    located = await permission_world.reader.locate(TenantId(tenant), Narrowing())

    assert located.tenant_exists is exists


async def test_locate_finds_a_tenant_that_has_only_its_tenants_row(
    permission_world: PermissionWorld,
) -> None:
    """A bootstrap leaves a new tenant with a ``tenants`` row and groups, but no project.

    Kills the mutant that drops the ``tenants`` half of the ``tenant_exists`` OR.
    """
    tenant = TenantId("CANARY-ROW-ONLY")
    assert not (await permission_world.reader.locate(tenant, Narrowing())).tenant_exists

    await permission_world.add_tenant_row(tenant)

    assert (await permission_world.reader.locate(tenant, Narrowing())).tenant_exists


async def test_locate_finds_a_tenant_that_has_only_a_project(
    permission_world: PermissionWorld,
) -> None:
    """A tenant whose projects predate the ``tenants`` table has no row of its own.

    Kills the mutant that drops the ``projects`` half of the ``tenant_exists`` OR.
    """
    tenant = TenantId("CANARY-PROJECT-ONLY")
    assert not (await permission_world.reader.locate(tenant, Narrowing())).tenant_exists

    await permission_world.add_project(tenant, ProjectId("canary-project-only"))

    assert (await permission_world.reader.locate(tenant, Narrowing())).tenant_exists


async def test_document_facts_gives_active_version_and_skips_unknown(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant without the ``document_id`` filter, which returns every document."""
    canary = permission_world.document("employees", CANARY_DOCUMENT_NAME)

    facts = await permission_world.reader.document_facts(
        [canary.document_id, DocumentId("doc_missing")]
    )

    assert set(facts) == {canary.document_id}
    assert canary.document_id == canary_document_id(EMPLOYEES_CANARY)
    assert facts[canary.document_id] == canary
    assert facts[canary.document_id].active_version_id == canary_version_id(EMPLOYEES_CANARY, 2)
    assert canary.labels.source_id == canary_source_id("employees")


async def test_document_facts_leaves_out_unlabelled_documents(
    permission_world: PermissionWorld,
) -> None:
    """A document without labels is left out like an unknown one, and nothing raises.

    Kills the mutant without the ``IS NOT NULL`` filters: the NULL labels would make
    ``SourceLabels`` raise, which surfaces as unavailable.
    """
    canary = permission_world.document("employees", CANARY_DOCUMENT_NAME)
    unlabelled = DocumentId("doc_unlabelled")
    await permission_world.add_unlabelled_document(unlabelled)

    facts = await permission_world.reader.document_facts([unlabelled, canary.document_id])

    assert set(facts) == {canary.document_id}


async def test_document_facts_of_no_ids_is_empty_without_touching_the_store(
    permission_world: PermissionWorld,
) -> None:
    """No IDs give an empty read-only mapping and no round trip, even on a broken store.

    Kills the mutants: the SQL reader sending a statement for an empty list, and the fake
    counting the call or checking its fail switch before it checks for no IDs.
    """
    before = permission_world.round_trips()
    healthy = await permission_world.reader.document_facts([])
    await permission_world.break_store()

    broken = await permission_world.reader.document_facts([])

    assert permission_world.round_trips() == before
    for facts in (healthy, broken):
        assert dict(facts) == {}
        assert not isinstance(facts, dict)


async def test_locate_and_document_facts_results_are_read_only(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant that returns plain dicts, which a caller could change."""
    canary = permission_world.document("employees", CANARY_DOCUMENT_NAME)

    located = await permission_world.reader.locate(
        TENANT, Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)}))
    )
    facts = await permission_world.reader.document_facts([canary.document_id])

    for mapping in (located.projects, located.sources, facts):
        assert not hasattr(mapping, "__setitem__")
        assert not isinstance(mapping, dict)


@pytest.mark.parametrize("method", LOOKUPS)
async def test_each_lookup_is_one_round_trip(
    method: str, permission_world: PermissionWorld
) -> None:
    """A lookup over two groups, three grants or many items is one statement (G6).

    Kills the mutant that reads the grants with one query per group.
    """
    loaded = await _load(permission_world, "hr.user")
    before = permission_world.round_trips()

    await _lookup(permission_world.reader, method, loaded)()

    assert permission_world.round_trips() - before == 1


@pytest.mark.parametrize("size", [200, 1000])
async def test_document_facts_for_many_ids_is_one_round_trip(
    size: int, permission_world: PermissionWorld
) -> None:
    """Up to 1,000 documents are read in one statement.

    Kills the mutants: one statement per document, and fixed-size batches.
    """
    canary_ids = [canary_document_id(document) for document in CANARY_CORPUS.documents]
    unknown = [DocumentId(f"doc_unknown_{number}") for number in range(size - len(canary_ids))]

    facts = await permission_world.reader.document_facts([*canary_ids, *unknown])

    assert set(facts) == set(canary_ids)
    assert permission_world.round_trips() == 1
