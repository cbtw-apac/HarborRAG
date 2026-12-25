"""The engine's AccessService works over the SQL reader, within the G6 budget."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthorizationUnavailableError,
    HarborValidationError,
)
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
from harborrag_core.security.access_rules import Action, CandidateRef
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    TENANT_B,
    CanaryKey,
    CanaryTenant,
    canary_document_id,
    canary_source_id,
    canary_version_id,
)
from harborrag_core.security.grants import CallerAccess, CallerKind
from harborrag_core.testing.access_fakes import KEY_LIFETIME
from harborrag_engine.security import AccessRequest, AccessService, AccessServiceOptions
from harborrag_engine.tools.access_arguments import access_request

from .conftest import SQL_WORLD_BACKENDS, PermissionWorld

pytestmark = [
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.parametrize("world_backend", SQL_WORLD_BACKENDS, indirect=True),
]

CANDIDATES = 1000
HR_SOURCES = frozenset({"employees", "recruiting"})
SEARCH_TOOL = "vector_search"
HIDDEN_CHARACTER_TENANT = f"{TENANT_B}\u200b"
HIDDEN_CHARACTER_KEY = CanaryKey(
    "hidden.user", CallerKind.USER, HIDDEN_CHARACTER_TENANT, (), "hidden.user@canary.example.com"
)
WITH_HIDDEN_CHARACTER_TENANT = replace(
    CANARY_CORPUS,
    tenants=(*CANARY_CORPUS.tenants, CanaryTenant(HIDDEN_CHARACTER_TENANT)),
    keys=(*CANARY_CORPUS.keys, HIDDEN_CHARACTER_KEY),
)
"""The corpus with a key of a tenant ID that only an earlier release accepted."""


class FakeClock:
    """A wall clock and a monotonic counter that start at the canary issue time."""

    def __init__(self) -> None:
        self.now: datetime = CANARY_ISSUED_AT
        self.ticks: float = 0.0

    def advance(self, seconds: float) -> None:
        """Move both clocks forward by ``seconds``."""
        self.now += timedelta(seconds=seconds)
        self.ticks += seconds

    def wall(self) -> datetime:
        """Return the wall-clock time."""
        return self.now

    def monotonic(self) -> float:
        """Return the monotonic time in seconds."""
        return self.ticks


def _service(world: PermissionWorld, clock: FakeClock) -> AccessService:
    """Return an access service for dev keys over the world's reader, on ``clock``."""
    return AccessService(
        world.reader,
        AccessServiceOptions(environment="dev"),
        clock=clock.wall,
        monotonic=clock.monotonic,
    )


def _candidates(count: int) -> tuple[list[CandidateRef], list[CandidateRef]]:
    """Return ``count`` candidates and the ones HR may read, in order.

    Every fifth candidate cycles through each version of each canary document; the rest
    name distinct unknown documents, so the lookup names hundreds of documents.
    """
    canary_refs = [
        (document, CandidateRef(canary_document_id(document), canary_version_id(document, n)))
        for document in CANARY_CORPUS.documents
        for n in range(1, document.superseded_versions + 2)
    ]
    candidates: list[CandidateRef] = []
    readable: list[CandidateRef] = []
    for number in range(count):
        if number % 5:
            candidates.append(
                CandidateRef(DocumentId(f"doc_unknown_{number}"), DocumentVersionId("ver_x"))
            )
            continue
        document, ref = canary_refs[(number // 5) % len(canary_refs)]
        candidates.append(ref)
        active = canary_version_id(document, document.superseded_versions + 1)
        if document.source_key in HR_SOURCES and ref.document_version_id == active:
            readable.append(ref)
    return candidates, readable


def _granted_source_ids(access: CallerAccess) -> set[str]:
    """Return the sources the caller's grants name."""
    return {str(grant.target.source_id) for grant in access.grants}


async def test_final_check_of_1000_candidates_is_one_statement(
    permission_world: PermissionWorld,
) -> None:
    """The final check reads every candidate's document in one statement (review focus 4).

    Kills the mutant that looks up each candidate on its own.
    """
    service = _service(permission_world, FakeClock())
    access = await service.context_for_key(permission_world.raw_keys["hr.user"])
    context = await service.check_request(access, AccessRequest(Action.SEARCH))
    assert context.scope is not None
    candidates, readable = _candidates(CANDIDATES)
    before = permission_world.round_trips()

    result = await service.final_check(context.scope, candidates, ref=lambda ref: ref)

    assert permission_world.round_trips() - before == 1
    assert list(result.kept) == readable
    assert {ref.document_id for ref in readable} == {
        canary_document_id(document)
        for document in CANARY_CORPUS.documents
        if document.source_key in HR_SOURCES
    }


@pytest.mark.parametrize(
    "world_corpus", [WITH_HIDDEN_CHARACTER_TENANT], ids=["hidden-character-tenant"]
)
async def test_a_key_of_a_tenant_id_the_rule_refuses_is_an_unreadable_row(
    permission_world: PermissionWorld,
) -> None:
    """Such a key is refused as unavailable, like every other stored row that cannot be read.

    Kills the mutant that loads the key: the tenant rule then fails while the scope of the
    request is built, as an error that no transport can name.
    """
    service = _service(permission_world, FakeClock())

    with pytest.raises(HarborAuthorizationUnavailableError, match="permission store unavailable"):
        await service.context_for_key(permission_world.raw_keys[HIDDEN_CHARACTER_KEY.name])


async def test_context_build_is_at_most_two_statements_then_none_while_cached(
    permission_world: PermissionWorld,
) -> None:
    """Building a context on an empty cache costs at most two statements, the rebuild none (G6).

    Kills the mutants: the key, its groups and its grants read in separate statements, and
    a second build inside the cache time reading the store again.
    """
    service = _service(permission_world, FakeClock())
    raw = permission_world.raw_keys["hr.user"]
    before = permission_world.round_trips()

    first = await service.context_for_key(raw)
    after_first = permission_world.round_trips()
    second = await service.context_for_key(raw)

    assert 1 <= after_first - before <= 2
    assert permission_world.round_trips() == after_first
    assert second.grants == first.grants


async def test_context_for_key_over_sql_compares_aware_expiry(
    permission_world: PermissionWorld,
) -> None:
    """Kills the mutant that reads expiry as a naive datetime: comparing it raises TypeError.

    It dies on SQLite only, because asyncpg already returns aware values.
    """
    service = _service(permission_world, FakeClock())

    access = await service.context_for_key(permission_world.raw_keys["hr.user"])

    assert access.key_expires_at == CANARY_ISSUED_AT + KEY_LIFETIME


async def test_revoked_grant_invisible_after_ttl_over_sql(
    permission_world: PermissionWorld,
) -> None:
    """A grant deleted in the database stops counting within 60 seconds.

    Kills the mutant that keeps a context cached for longer than 60 seconds.
    """
    clock = FakeClock()
    service = _service(permission_world, clock)
    raw = permission_world.raw_keys["hr.user"]
    employees = str(canary_source_id("employees"))
    await service.context_for_key(raw)
    await permission_world.revoke_grant("HR", "employees")
    before = permission_world.round_trips()

    clock.advance(59)
    assert employees in _granted_source_ids(await service.context_for_key(raw))
    assert permission_world.round_trips() == before

    clock.advance(2)
    assert employees not in _granted_source_ids(await service.context_for_key(raw))
    assert permission_world.round_trips() == before + 1


async def test_a_tenant_with_a_control_character_is_refused_before_the_store(
    permission_world: PermissionWorld,
) -> None:
    """A tool call naming a tenant with a NUL is refused as invalid, and the store is not read.

    The caller reaches every tenant, so the tenant would be looked up. PostgreSQL text cannot
    hold a NUL, so that lookup failed as an outage there, and as not found on SQLite. A
    well-formed tenant reaches the store first, so the refusal is the argument check's.

    Mutant killed: the tool's ``tenant_id`` passed on with its control characters.
    """
    await permission_world.grant_every_tenant("Engineering")
    service = _service(permission_world, FakeClock())
    caller = await service.context_for_key(permission_world.raw_keys["eng.user"])
    reached = await service.check_request(
        caller, access_request(SEARCH_TOOL, {"query": "q", "tenant_id": TENANT_B})
    )
    before = permission_world.round_trips()

    with pytest.raises(HarborValidationError) as raised:
        await service.check_request(
            caller, access_request(SEARCH_TOOL, {"query": "q", "tenant_id": f"{TENANT_B}\x00"})
        )

    assert reached.tenant_id == TENANT_B
    assert str(raised.value) == TENANT_ID_CHARACTER_MESSAGE
    assert permission_world.round_trips() == before
