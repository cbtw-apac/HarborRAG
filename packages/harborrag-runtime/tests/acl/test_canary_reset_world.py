"""The canary reset over real stores: idempotent, refusing, and true to the corpus.

Each test opens a live canary world of its own: a fresh migrated database and Qdrant, reset
once through the admin service and the release sink. The access cache runs on a clock that
moves only when the test advances it, so a test that revokes a grant sees the change only
after the cache time, as callers do.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio

from harborrag_core.contracts.errors import CanaryResetRefusedError, HarborAuthError
from harborrag_core.schemas.ids import GrantId, TenantId
from harborrag_core.security.access_admin import MAX_ADMIN_PAGE_LIMIT, AuditAction
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    CanaryDocument,
    canary_source_scope_id,
)
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.retrieval.service.contracts import RuntimeRetrievalReport
from harborrag_runtime.testing.acl_live_world import (
    CanaryEndpoints,
    LiveCanaryWorld,
    LiveWorldOptions,
    live_canary_world,
)

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

CANARY_TOKEN = re.compile(r"CANARY(?:-[A-Z]+)+")
"""A canary token, such as ``CANARY-EMPLOYEES``, matched whole."""
CACHE_TTL = timedelta(seconds=2)
PAST_CACHE_TTL = CACHE_TTL.total_seconds() + 1
"""Seconds to advance the access cache clock so every cached context expires."""
TENANT_A_ID = TenantId(TENANT_A)
EXTRA_TOKEN = "CANARY-EXTRA"
EXTRA_READERS = ("eng.user", "acl.admin")
"""Keys whose grants reach the extra source: a project grant and a tenant admin grant."""
EXTRA_OUTSIDERS = ("hr.user", "tenantb.user", "nogroup.user", "workflow.service")
STRAY_TOKEN = "CANARY-STRAY"
STRAY = CanaryDocument("tech", "stray.md", f"A note the corpus does not name: {STRAY_TOKEN}.")
"""A document of the TECH source that is not in the corpus."""


@dataclass
class _Clock:
    """A monotonic clock that moves only when a test advances it.

    Attributes:
        now: The current reading, in seconds.
    """

    now: float = 1_000.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the reading forward by ``seconds``."""
        self.now += seconds


@pytest.fixture
def clock() -> _Clock:
    """Return the access cache clock of the test's world."""
    return _Clock()


@pytest_asyncio.fixture
async def reset_world(
    live_endpoints: CanaryEndpoints, clock: _Clock
) -> AsyncIterator[LiveCanaryWorld]:
    """Yield a live canary world of the test's own, its access cache on ``clock``."""
    options = LiveWorldOptions(cache_ttl=CACHE_TTL, monotonic=clock)
    async with live_canary_world(live_endpoints, options=options) as opened:
        yield opened


def _tokens(report: RuntimeRetrievalReport) -> set[str]:
    """Return every whole canary token anywhere in the report."""
    return set(CANARY_TOKEN.findall(repr(report)))


async def _finds(reset_world: LiveCanaryWorld, key_name: str, token: str) -> bool:
    """Tell whether a search of ``token`` by the key returns that token."""
    return token in _tokens(await reset_world.search(key_name, token))


async def _admin(reset_world: LiveCanaryWorld) -> CallerAccess:
    """Return the acting admin of CANARY-TENANT-A, through the access service."""
    return await reset_world.access.context_for_key(reset_world.acting_admin_key.get_secret_value())


async def _grant_id(reset_world: LiveCanaryWorld, group_name: str, source_key: str) -> GrantId:
    """Return the ID of the grant a CANARY-TENANT-A group holds on one corpus source."""
    actor = await _admin(reset_world)
    groups = await reset_world.admin.list_groups(actor, limit=MAX_ADMIN_PAGE_LIMIT, cursor=None)
    group_id = next(group.group_id for group in groups.items if group.name == group_name)
    grants = await reset_world.admin.list_grants(
        actor, group_id=group_id, limit=MAX_ADMIN_PAGE_LIMIT, cursor=None
    )
    source_id = reset_world.last_reset.source_ids[source_key]
    return next(grant.grant_id for grant in grants.items if grant.target.source_id == source_id)


async def _point_counts(reset_world: LiveCanaryWorld) -> dict[str, int]:
    """Return the point count of each corpus tenant."""
    return {
        tenant.tenant_id: await reset_world.point_count(tenant.tenant_id)
        for tenant in CANARY_CORPUS.tenants
    }


async def _audit_rows(reset_world: LiveCanaryWorld) -> dict[AuditAction, int]:
    """Return how many audit rows hold each action, zero included."""
    return {action: await reset_world.audit_count(action) for action in AuditAction}


def _graph_scopes(reset_world: LiveCanaryWorld) -> Counter[str]:
    """Return how many graph nodes and relations each source scope holds."""
    graph = reset_world.graph
    return Counter(
        record.source_scope_id for record in (*graph.nodes.values(), *graph.relations.values())
    )


async def test_reset_twice_same_snapshot_and_no_new_versions(reset_world: LiveCanaryWorld) -> None:
    """A second reset gives the same snapshot and adds no version, point or embedding.

    It still issues new keys: a key from the first reset no longer opens anything, so the
    second reset really ran and no warm cache answered for it.

    Mutants killed: every release forced to reprocess, which reads and parses every
    document again; the second reset not run at all; a revoked key still answered from the
    access cache, because the admin service does not drop it there.
    """
    first = reset_world.last_reset
    old_key = first.keys["eng.user"].get_secret_value()
    assert await _finds(reset_world, "eng.user", "CANARY-TECH")
    versions = (await reset_world.row_counts())["document_versions"]
    points = await _point_counts(reset_world)
    embedded = len(reset_world.embed.inputs)
    parsed = reset_world.parser.calls
    assert embedded > 0
    assert parsed > 0

    second = await reset_world.reset_again()

    assert second.snapshot == first.snapshot
    assert (await reset_world.row_counts())["document_versions"] == versions
    assert await _point_counts(reset_world) == points
    assert len(reset_world.embed.inputs) == embedded
    assert reset_world.parser.calls == parsed
    with pytest.raises(HarborAuthError):
        await reset_world.access.context_for_key(old_key)
    assert await _finds(reset_world, "eng.user", "CANARY-TECH")


async def test_union_of_groups_keeps_recruiting_until_both_grants_are_revoked(
    reset_world: LiveCanaryWorld, clock: _Clock
) -> None:
    """hr.user reads RECRUITING through HR or Recruitment, until both grants are revoked.

    hr.user also finds EMPLOYEES, which only HR grants, so neither group alone builds the scope.

    Mutant killed: the caller's scope built from the grants of one of its groups only.
    """
    actor = await _admin(reset_world)
    assert await _finds(reset_world, "hr.user", "CANARY-EMPLOYEES")
    assert await _finds(reset_world, "hr.user", "CANARY-RECRUITING")

    await reset_world.admin.revoke_grant(
        actor, grant_id=await _grant_id(reset_world, "HR", "recruiting")
    )
    clock.advance(PAST_CACHE_TTL)

    assert await _finds(reset_world, "hr.user", "CANARY-RECRUITING")

    await reset_world.admin.revoke_grant(
        actor, grant_id=await _grant_id(reset_world, "Recruitment", "recruiting")
    )
    clock.advance(PAST_CACHE_TTL)

    assert not await _finds(reset_world, "hr.user", "CANARY-RECRUITING")
    assert await _finds(reset_world, "hr.user", "CANARY-EMPLOYEES")


async def test_project_grant_reaches_a_new_source_without_a_new_grant(
    reset_world: LiveCanaryWorld,
) -> None:
    """A source added to a granted project is found at once; the next reset removes it.

    Engineering's grant on the internal engineering project reaches the extra source, and so
    does the tenant admin grant; no other key finds it, and no grant is added. Each tenant's
    point count and graph scope is back where it started once the reset removed the source.

    Mutants killed: the project arm dropped from the vector access filter, so eng.user
    cannot reach the new source; the extra source left in place by the reset; a removal that
    leaves the connection row, the points or the graph records behind.
    """
    grants_added = await reset_world.audit_count(AuditAction.GRANT_ADDED)
    points = await _point_counts(reset_world)
    graph = _graph_scopes(reset_world)

    await reset_world.add_extra_source("extra")
    assert _graph_scopes(reset_world)[canary_source_scope_id("extra")] > 0

    for key_name in EXTRA_READERS:
        assert await _finds(reset_world, key_name, EXTRA_TOKEN), key_name
    for key_name in EXTRA_OUTSIDERS:
        assert not await _finds(reset_world, key_name, EXTRA_TOKEN), key_name
    assert await reset_world.audit_count(AuditAction.GRANT_ADDED) == grants_added

    reset = await reset_world.reset_again()

    assert not await _finds(reset_world, "eng.user", EXTRA_TOKEN)
    assert await _point_counts(reset_world) == points
    assert _graph_scopes(reset_world) == graph
    assert (TENANT_A, PROJECT_INTERNAL, "extra") not in reset.snapshot.sources
    assert "extra" not in {
        source.source_key for source in await reset_world.sink.sources(TENANT_A_ID)
    }


@pytest.mark.parametrize("tenant_id", ["DEFAULT", "CANARY-NOPE"])
async def test_reset_for_a_non_test_tenant_changes_no_rows_or_points(
    reset_world: LiveCanaryWorld, tenant_id: str
) -> None:
    """A reset naming a tenant outside the corpus refuses and writes nothing.

    Mutant killed: the guard that refuses a tenant without the test prefix or outside the
    corpus, which lets the reset go on to that tenant.
    """
    rows = await reset_world.row_counts()
    points = await _point_counts(reset_world)
    keys = reset_world.last_reset

    with pytest.raises(CanaryResetRefusedError):
        await reset_world.reset_again(tenants=[tenant_id])

    assert await reset_world.row_counts() == rows
    assert await _point_counts(reset_world) == points
    assert reset_world.last_reset is keys


async def test_revoked_hr_employees_grant_drops_employees_without_touching_vectors(
    reset_world: LiveCanaryWorld, clock: _Clock
) -> None:
    """Revoking HR's EMPLOYEES grant hides EMPLOYEES from hr.user once the cache time passes.

    The revocation writes one audit row, a ``GRANT_REVOKED`` one, and nothing else: no
    point, vector or embedding changes, because access is checked at query time, never
    stamped into the index.

    Mutants killed: ``revoke_grant`` applying nothing, so EMPLOYEES stays and no audit row is
    written; ``audit_count`` counting every row whatever its action, so a revocation
    recorded under another action would still pass.
    """
    actor = await _admin(reset_world)
    assert await _finds(reset_world, "hr.user", "CANARY-EMPLOYEES")
    points = await reset_world.point_count(TENANT_A)
    sample = await reset_world.sample_vector(TENANT_A)
    audit = await _audit_rows(reset_world)
    embedded = len(reset_world.embed.inputs)

    await reset_world.admin.revoke_grant(
        actor, grant_id=await _grant_id(reset_world, "HR", "employees")
    )
    clock.advance(PAST_CACHE_TTL)

    assert len(reset_world.embed.inputs) == embedded
    assert not await _finds(reset_world, "hr.user", "CANARY-EMPLOYEES")
    assert await reset_world.point_count(TENANT_A) == points
    assert await reset_world.sample_vector(TENANT_A) == sample
    revoked = AuditAction.GRANT_REVOKED
    assert await _audit_rows(reset_world) == {**audit, revoked: audit[revoked] + 1}


async def test_reset_retires_a_document_of_a_corpus_source_the_corpus_does_not_name(
    reset_world: LiveCanaryWorld,
) -> None:
    """A stray document of the TECH source is found until the next reset retires it.

    The reset leaves the source holding exactly its corpus documents: the stray one's points
    are cleaned, so the point count is back where it was, and no key finds its token.

    Mutant killed: ``ingest`` that only adds or keeps documents, so a token dropped from the
    corpus stays searchable after every reset.
    """
    points = await _point_counts(reset_world)
    tech = next(
        source
        for source in await reset_world.sink.sources(TENANT_A_ID)
        if source.source_key == "tech"
    )
    documents = [document for document in CANARY_CORPUS.documents if document.source_key == "tech"]
    await reset_world.sink.ingest(tech, [*documents, STRAY], tenant_id=TENANT_A_ID)
    assert await _finds(reset_world, "eng.user", STRAY_TOKEN)

    await reset_world.reset_again()

    for expected in CANARY_CORPUS.expected:
        assert not await _finds(reset_world, expected.key_name, STRAY_TOKEN), expected.key_name
    assert await _point_counts(reset_world) == points
    assert await _finds(reset_world, "eng.user", "CANARY-TECH")


async def test_reset_of_one_tenant_keeps_the_other_tenants_keys(
    reset_world: LiveCanaryWorld,
) -> None:
    """Resetting CANARY-TENANT-B alone leaves CANARY-TENANT-A's keys, points and admin.

    The world keeps each tenant's keys from that tenant's last reset, so eng.user still
    searches with its first key, and the old TENANT-B key is refused.

    Mutant killed: the world taking every key from the last reset alone, which loses the
    keys of the tenants it did not reset.
    """
    first = reset_world.last_reset
    points = await reset_world.point_count(TENANT_A)
    old_tenant_b_key = first.keys["tenantb.user"].get_secret_value()

    second = await reset_world.reset_again(tenants=[TENANT_B])

    assert set(second.keys) == {"tenantb.user"}
    assert reset_world.acting_admin_key == first.admin_keys[TENANT_A_ID]
    assert reset_world.keys["eng.user"] == first.keys["eng.user"]
    assert await _finds(reset_world, "eng.user", "CANARY-TECH")
    assert await _finds(reset_world, "tenantb.user", "CANARY-TENANTB")
    assert await _admin(reset_world) is not None
    assert await reset_world.point_count(TENANT_A) == points
    with pytest.raises(HarborAuthError):
        await reset_world.access.context_for_key(old_tenant_b_key)
